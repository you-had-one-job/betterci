package main

import (
	"crypto"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/sigstore/sigstore/pkg/signature"
	"github.com/theupdateframework/go-tuf/v2/metadata"
)

const (
	rootLife = 5 * 365 * 24 * time.Hour
	listLife = 365 * 24 * time.Hour
)

type (
	rootMeta      = metadata.Metadata[metadata.RootType]
	targetsMeta   = metadata.Metadata[metadata.TargetsType]
	snapshotMeta  = metadata.Metadata[metadata.SnapshotType]
	timestampMeta = metadata.Metadata[metadata.TimestampType]
)

// listRoles are signed by the one key a release job holds. Root is not.
var listRoles = []string{metadata.TARGETS, metadata.SNAPSHOT, metadata.TIMESTAMP}

type key struct {
	signature.Signer
	pub  *metadata.Key
	id   string
	text string
}

func newKey() (*key, error) {
	_, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	return parseKey("releaser-ed25519:" + base64.StdEncoding.EncodeToString(priv.Seed()))
}

func parseKey(text string) (*key, error) {
	text = strings.TrimSpace(text)
	seed, err := base64.StdEncoding.DecodeString(strings.TrimPrefix(text, "releaser-ed25519:"))
	if err != nil || len(seed) != ed25519.SeedSize || !strings.HasPrefix(text, "releaser-ed25519:") {
		return nil, errors.New("not a releaser signing key")
	}
	priv := ed25519.NewKeyFromSeed(seed)
	s, err := signature.LoadSigner(priv, crypto.Hash(0))
	if err != nil {
		return nil, err
	}
	pub, err := metadata.KeyFromPublicKey(priv.Public())
	if err != nil {
		return nil, err
	}
	id, err := pub.ID()
	if err != nil {
		return nil, err
	}
	return &key{s, pub, id, text}, nil
}

func readKey(path string) (*key, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	k, err := parseKey(string(b))
	if err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	return k, nil
}

func writeNew(path, text string, mode os.FileMode) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	_, err = f.WriteString(text)
	return errors.Join(err, f.Close())
}

// initRoot makes a program's first root and its keys: two root keys, either of
// which can replace the other, and the release key.
func initRoot(roots, keys string) error {
	main, err := newKey()
	if err != nil {
		return err
	}
	spare, err := newKey()
	if err != nil {
		return err
	}
	release, err := newKey()
	if err != nil {
		return err
	}
	root := metadata.Root(time.Now().UTC().Add(rootLife))
	root.Signed.ConsistentSnapshot = true
	for _, k := range []*key{main, spare} {
		if err := root.Signed.AddKey(k.pub, metadata.ROOT); err != nil {
			return err
		}
	}
	for _, role := range listRoles {
		if err := root.Signed.AddKey(release.pub, role); err != nil {
			return err
		}
	}
	b, err := signRoot(root, main)
	if err != nil {
		return err
	}
	for name, k := range map[string]*key{"root.key": main, "root-spare.key": spare, "release.key": release} {
		if err := writeNew(filepath.Join(keys, name), k.text+"\n", 0o600); err != nil {
			return err
		}
	}
	return writeNew(filepath.Join(roots, "1.root.json"), string(b), 0o644)
}

// rotate replaces the release key, and the other root key if it was lost.
func rotate(roots, rootKey, releaseOut, newSpareOut string) error {
	_, cur, err := localRoot(roots)
	if err != nil {
		return err
	}
	rk, err := readKey(rootKey)
	if err != nil {
		return err
	}
	if !contains(cur.Signed.Roles[metadata.ROOT].KeyIDs, rk.id) {
		return fmt.Errorf("%s is not a root key of this program", rootKey)
	}
	release, err := newKey()
	if err != nil {
		return err
	}
	next := *cur
	next.Signed.Version++
	next.Signed.Expires = time.Now().UTC().Add(rootLife)
	for _, role := range listRoles {
		for _, id := range append([]string{}, next.Signed.Roles[role].KeyIDs...) {
			if err := next.Signed.RevokeKey(id, role); err != nil {
				return err
			}
		}
		if err := next.Signed.AddKey(release.pub, role); err != nil {
			return err
		}
	}
	var spare *key
	if newSpareOut != "" {
		if spare, err = newKey(); err != nil {
			return err
		}
		for _, id := range append([]string{}, next.Signed.Roles[metadata.ROOT].KeyIDs...) {
			if id != rk.id {
				if err := next.Signed.RevokeKey(id, metadata.ROOT); err != nil {
					return err
				}
			}
		}
		if err := next.Signed.AddKey(spare.pub, metadata.ROOT); err != nil {
			return err
		}
	}
	b, err := signRoot(&next, rk)
	if err != nil {
		return err
	}
	if err := writeNew(releaseOut, release.text+"\n", 0o600); err != nil {
		return err
	}
	if spare != nil {
		if err := writeNew(newSpareOut, spare.text+"\n", 0o600); err != nil {
			return err
		}
	}
	return writeNew(filepath.Join(roots, fmt.Sprintf("%d.root.json", next.Signed.Version)), string(b), 0o644)
}

func signRoot(root *rootMeta, k *key) ([]byte, error) {
	root.ClearSignatures()
	if _, err := root.Sign(k); err != nil {
		return nil, err
	}
	if err := root.VerifyDelegate(metadata.ROOT, root); err != nil {
		return nil, err
	}
	return root.ToBytes(true)
}

// localRoot returns the newest root a project keeps, after checking that each
// one was signed by the one before.
func localRoot(dir string) (map[string][]byte, *rootMeta, error) {
	files := map[string][]byte{}
	var cur *rootMeta
	for v := int64(1); ; v++ {
		name := fmt.Sprintf("%d.root.json", v)
		b, err := os.ReadFile(filepath.Join(dir, name))
		if errors.Is(err, os.ErrNotExist) && cur != nil {
			return files, cur, nil
		}
		if err != nil {
			return nil, nil, err
		}
		if cur, err = nextRoot(cur, b, v); err != nil {
			return nil, nil, fmt.Errorf("%s: %w", name, err)
		}
		files[name] = b
	}
}

func nextRoot(prev *rootMeta, b []byte, version int64) (*rootMeta, error) {
	next, err := metadata.Root().FromBytes(b)
	if err != nil {
		return nil, err
	}
	if next.Signed.Version != version {
		return nil, fmt.Errorf("says it is version %d", next.Signed.Version)
	}
	if prev != nil {
		if err := prev.VerifyDelegate(metadata.ROOT, next); err != nil {
			return nil, err
		}
	}
	return next, next.VerifyDelegate(metadata.ROOT, next)
}

func contains(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}
