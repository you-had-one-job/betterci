package main

import (
	"bytes"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/theupdateframework/go-tuf/v2/metadata"
	"golang.org/x/mod/semver"
)

// metadataDir holds a program's TUF metadata in a package repository.
const metadataDir = "tuf"

// keepLists bounds how many old lists stay, for readers that are part way through one.
const keepLists = 20

// maxList stops a stolen key from using up the numbers.
const maxList = 1 << 40

type publisher struct {
	place place
	lists folder
	key   *key
	roots map[string][]byte
	root  *rootMeta
	say   func(string, ...any)
}

func newPublisher(to place, keyText, roots string) (*publisher, error) {
	k, err := parseKey(keyText)
	if err != nil {
		return nil, err
	}
	files, root, err := localRoot(roots)
	if err != nil {
		return nil, err
	}
	for _, role := range listRoles {
		if !contains(root.Signed.Roles[role].KeyIDs, k.id) {
			return nil, fmt.Errorf("the signing key isn't the one in %d.root.json; use the key made with that file", root.Signed.Version)
		}
	}
	if left := time.Until(root.Signed.Expires); left < 90*24*time.Hour {
		return nil, fmt.Errorf("%d.root.json expires in %d days; run releaser rotate with a root key", root.Signed.Version, int(left.Hours()/24))
	}
	return &publisher{place: to, key: k, roots: files, root: root, say: func(f string, a ...any) { fmt.Printf("releaser: "+f+"\n", a...) }}, nil
}

func versioned(name, role string) (int64, bool) {
	n, ok := strings.CutSuffix(name, "."+role+".json")
	v, err := strconv.ParseInt(n, 10, 64)
	return v, ok && err == nil && v > 0 && v <= maxList
}

// newest returns the newest list signed by the current key, and the highest
// number in use, which may be on a list that a stolen key signed.
func (p *publisher) newest() (*targetsMeta, int64, []file, error) {
	var all []file
	var err error
	if p.lists != nil {
		all, err = p.lists.list()
	}
	if err != nil {
		return nil, 0, nil, err
	}
	lists := map[int64]file{}
	for _, f := range all {
		if v, ok := versioned(f.name, metadata.TARGETS); ok {
			lists[v] = f
		}
	}
	numbers := slices.Sorted(maps.Keys(lists))
	slices.Reverse(numbers)
	for _, v := range numbers {
		b, err := p.lists.get(lists[v])
		if err != nil {
			return nil, 0, nil, err
		}
		t, err := metadata.Targets().FromBytes(b)
		if err == nil && t.Signed.Version == v && p.root.VerifyDelegate(metadata.TARGETS, t) == nil {
			return t, numbers[0], all, nil
		}
		if p.root.Signed.Version == 1 {
			return nil, 0, nil, fmt.Errorf("%s isn't signed by this program's key", lists[v].name)
		}
		p.say("%s isn't signed by the current key, so it's ignored", lists[v].name)
	}
	empty := metadata.Targets(time.Now().UTC().Add(listLife))
	empty.Signed.Version = 0
	if len(numbers) == 0 {
		return empty, 0, all, nil
	}
	return empty, numbers[0], all, nil
}

// change edits the list and publishes it, starting over if another job got in first.
func (p *publisher) change(version string, edit func(*targetsMeta) (bool, error)) error {
	from, to, err := p.place.metadata(version)
	if err != nil {
		return err
	}
	for try := 0; try < 10; try++ {
		p.lists = from
		cur, top, all, err := p.newest()
		if err != nil {
			return err
		}
		changed, err := edit(cur)
		if err != nil {
			return err
		}
		stale := cur.Signed.Version < top && len(cur.Signed.Targets) > 0
		if !changed && !stale {
			if from == nil {
				return nil // nothing published yet
			}
			if err := p.addRoots(all); err != nil {
				return err
			}
			return p.finish()
		}
		if from != to {
			p.lists = to
			if all, err = to.list(); err != nil {
				return err
			}
		}
		if err := p.addRoots(all); err != nil {
			return err
		}
		cur.Signed.Version = top + 1
		cur.Signed.Expires = time.Now().UTC().Add(listLife)
		b, err := signed(p, metadata.TARGETS, cur)
		if err != nil {
			return err
		}
		err = p.lists.create(fmt.Sprintf("%d.targets.json", cur.Signed.Version), b)
		if errors.Is(err, errExists) {
			p.say("another job published list %d first; trying again", cur.Signed.Version)
			time.Sleep(time.Duration(try+1) * 300 * time.Millisecond)
			continue
		}
		if err != nil {
			return err
		}
		return p.finish()
	}
	return errors.New("other jobs kept publishing; run this again")
}

// addRoots puts the root files that are missing next to the list.
func (p *publisher) addRoots(have []file) error {
	for name, b := range p.roots {
		if slices.ContainsFunc(have, func(f file) bool { return f.name == name }) {
			continue
		}
		if err := p.lists.create(name, b); err != nil && !errors.Is(err, errExists) {
			return err
		}
	}
	return nil
}

func signed[T metadata.Roles](p *publisher, role string, m *metadata.Metadata[T]) ([]byte, error) {
	m.ClearSignatures()
	if _, err := m.Sign(p.key); err != nil {
		return nil, err
	}
	if err := p.root.VerifyDelegate(role, m); err != nil {
		return nil, err
	}
	return m.ToBytes(false)
}

// finish points the timestamp at the newest list. Readers fetch the timestamp
// first, so a list isn't live before this. It also completes the work of a job
// that died part way, and looks again afterwards in case a newer list arrived.
func (p *publisher) finish() error {
	for try := 0; try < 10; try++ {
		t, _, all, err := p.newest()
		if err != nil {
			return err
		}
		v := t.Signed.Version
		if v == 0 {
			return nil // nothing published yet
		}
		snapName := fmt.Sprintf("%d.snapshot.json", v)
		snapped, stamped := false, false
		var snap, stamp *file
		for _, f := range all {
			switch f.name {
			case snapName:
				snap = &f
				snapped, err = p.isList(f, metadata.SNAPSHOT, v)
			case "timestamp.json":
				stamp = &f
				stamped, err = p.isList(f, metadata.TIMESTAMP, v)
			}
			if err != nil {
				return err
			}
		}
		if snapped && stamped {
			return errors.Join(p.prune(all, v), p.place.done(p.lists))
		}
		if !snapped {
			s := metadata.Snapshot(t.Signed.Expires)
			s.Signed.Version = v
			s.Signed.Meta["targets.json"] = metadata.MetaFile(v)
			b, err := signed(p, metadata.SNAPSHOT, s)
			if err != nil {
				return err
			}
			if err := p.set(snap, snapName, b); err != nil {
				return err
			}
		}
		if stamped {
			continue
		}
		ts := metadata.Timestamp(t.Signed.Expires)
		ts.Signed.Version = v
		ts.Signed.Meta["snapshot.json"] = metadata.MetaFile(v)
		b, err := signed(p, metadata.TIMESTAMP, ts)
		if err != nil {
			return err
		}
		if err := p.set(stamp, "timestamp.json", b); err != nil {
			return err
		}
	}
	return errors.New("the list kept changing; run this again")
}

// set writes a metadata file. If another job was faster, finish looks again.
func (p *publisher) set(old *file, name string, b []byte) error {
	var err error
	if old == nil {
		err = p.lists.create(name, b)
	} else {
		err = p.lists.replace(*old, b)
	}
	if errors.Is(err, errExists) {
		return nil
	}
	return err
}

// isList says whether a file is this role's list v, signed by the current key.
func (p *publisher) isList(f file, role string, v int64) (bool, error) {
	b, err := p.lists.get(f)
	if isCode(err, 404) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if role == metadata.SNAPSHOT {
		s, err := metadata.Snapshot().FromBytes(b)
		return err == nil && s.Signed.Version == v && p.root.VerifyDelegate(role, s) == nil, nil
	}
	ts, err := metadata.Timestamp().FromBytes(b)
	return err == nil && ts.Signed.Version == v && p.root.VerifyDelegate(role, ts) == nil, nil
}

func (p *publisher) prune(all []file, v int64) error {
	for _, f := range all {
		for _, role := range []string{metadata.TARGETS, metadata.SNAPSHOT} {
			if n, ok := versioned(f.name, role); ok && n <= v-keepLists {
				if err := p.lists.remove(f); err != nil {
					return err
				}
			}
		}
	}
	return nil
}

// publish puts a version's files on its release page and adds them to the list.
func (p *publisher) publish(version, dist string) error {
	if !semver.IsValid(version) {
		return fmt.Errorf("the tag %q must look like v1.2.3", version)
	}
	paths, err := filepath.Glob(filepath.Join(dist, "*"))
	if err != nil {
		return err
	}
	files := map[string][]byte{}
	for _, path := range paths {
		if files[filepath.Base(path)], err = os.ReadFile(path); err != nil {
			return err
		}
	}
	if len(files) == 0 {
		return fmt.Errorf("no files in %s", dist)
	}
	for name := range files {
		if isMetadata(name) {
			return fmt.Errorf("%s is a name that TUF uses; call the file something else", name)
		}
	}
	entries := map[string]*metadata.TargetFiles{}
	for name, b := range files {
		target := version + "/" + name
		if entries[target], err = metadata.TargetFile().FromBytes(target, b, "sha256"); err != nil {
			return err
		}
	}
	return p.change(version, func(t *targetsMeta) (bool, error) {
		old := map[string]*metadata.TargetFiles{}
		for name, f := range t.Signed.Targets {
			if strings.HasPrefix(name, version+"/") {
				old[name] = f
			}
		}
		if len(old) > 0 {
			same := len(old) == len(entries)
			for name, f := range entries {
				same = same && old[name] != nil && old[name].Equal(*f)
			}
			if !same {
				return false, fmt.Errorf("%s is already published with different files; use a new version", version)
			}
			p.say("%s is already published; checking its files", version)
			return false, p.upload(version, files)
		}
		if slices.Contains(withdrawn(t), any(version)) {
			return false, fmt.Errorf("%s was withdrawn; use a new version", version)
		}
		if err := p.upload(version, files); err != nil {
			return false, err
		}
		for name, f := range entries {
			t.Signed.Targets[name] = f
		}
		p.say("publishing %s", version)
		return true, nil
	})
}

// isMetadata says whether a release page could need this name for the list.
func isMetadata(name string) bool {
	for _, role := range []string{metadata.ROOT, metadata.TARGETS, metadata.SNAPSHOT} {
		if _, ok := versioned(name, role); ok {
			return true
		}
	}
	return name == "timestamp.json"
}

func isPrerelease(version string) bool { return semver.Prerelease(version) != "" }

// upload makes a version's files what they should be.
func (p *publisher) upload(version string, files map[string][]byte) error {
	to, err := p.place.version(version)
	if err != nil {
		return err
	}
	all, err := to.list()
	if err != nil {
		return err
	}
	old := map[string]file{}
	for _, f := range all {
		old[f.name] = f
	}
	for _, name := range slices.Sorted(maps.Keys(files)) {
		f, there := old[name]
		if !there {
			if err := to.create(name, files[name]); err != nil {
				return err
			}
			continue
		}
		b, err := to.get(f)
		if err != nil {
			return err
		}
		if !bytes.Equal(b, files[name]) {
			if err := to.replace(f, files[name]); err != nil {
				return err
			}
		}
	}
	return nil
}

// withdrawn names the versions that may not come back. TUF readers ignore the field.
func withdrawn(t *targetsMeta) []any {
	v, _ := t.Signed.UnrecognizedFields["withdrawn"].([]any)
	return v
}

// withdraw takes a version off the list, so the one before is current again.
func (p *publisher) withdraw(version string) error {
	n := 0
	err := p.change("", func(t *targetsMeta) (bool, error) {
		n = 0
		for name := range t.Signed.Targets {
			if strings.HasPrefix(name, version+"/") {
				delete(t.Signed.Targets, name)
				n++
			}
		}
		if n > 0 {
			if t.Signed.UnrecognizedFields == nil {
				t.Signed.UnrecognizedFields = map[string]any{}
			}
			t.Signed.UnrecognizedFields["withdrawn"] = append(withdrawn(t), version)
		}
		return n > 0, nil // with nothing to do, this still finishes a job that died
	})
	if err == nil && n == 0 {
		err = fmt.Errorf("%s isn't on the list", version)
	}
	return err
}

// renew signs the list again before it expires.
func (p *publisher) renew(within time.Duration) error {
	return p.change("", func(t *targetsMeta) (bool, error) {
		return len(t.Signed.Targets) > 0 && time.Until(t.Signed.Expires) < within, nil
	})
}
