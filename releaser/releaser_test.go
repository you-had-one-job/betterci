package main

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/theupdateframework/go-tuf/v2/metadata"
	"github.com/theupdateframework/go-tuf/v2/metadata/config"
	"github.com/theupdateframework/go-tuf/v2/metadata/updater"
	"golang.org/x/mod/semver"
)

// forge stands in for a package repository, or for GitHub and its release pages.
type forge struct {
	*httptest.Server
	sync.Mutex
	kind          string // github or packages
	private       bool
	next          int
	dirs          map[string][]stored // versions, and the metadata
	releases      []string            // tags; a release's number is its place here
	latest        string
	writes, dieAt int // the write that kills the job, before or after it happens
	dieAfter      bool
}

type stored struct {
	id, name string
	data     *[]byte
}

const project = "/me/tool"

func newForge(t *testing.T, kind string, private bool) *forge {
	f := &forge{kind: kind, private: private, dirs: map[string][]stored{}}
	f.Server = httptest.NewServer(f)
	t.Cleanup(f.Close)
	return f
}

func (f *forge) find(dir string, match func(stored) bool) (int, *stored) {
	i := slices.IndexFunc(f.dirs[dir], match)
	if i < 0 {
		return i, nil
	}
	return i, &f.dirs[dir][i]
}

func (f *forge) add(dir, name string, b []byte) string {
	f.next++
	f.dirs[dir] = append(f.dirs[dir], stored{strconv.Itoa(f.next), name, &b})
	return strconv.Itoa(f.next)
}

func (f *forge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	f.Lock()
	defer f.Unlock()
	login := r.Header.Get("Authorization") == "token good"
	if r.Method != "GET" && login {
		f.writes++
		if f.writes == f.dieAt {
			if !f.dieAfter {
				w.WriteHeader(500)
				return
			}
			w = httptest.NewRecorder()
			defer panic(http.ErrAbortHandler)
		}
	}
	code, out := f.answer(r, login, body)
	w.WriteHeader(code)
	if b, ok := out.([]byte); ok {
		w.Write(b)
	} else if out != nil {
		json.NewEncoder(w).Encode(out)
	}
}

func (f *forge) answer(r *http.Request, login bool, body []byte) (int, any) {
	path := r.URL.Path
	if rest, ok := strings.CutPrefix(path, "/api/packages/me/generic/tool/"); ok {
		dir, name, _ := strings.Cut(rest, "/")
		i, s := f.find(dir, func(s stored) bool { return s.name == name })
		switch {
		case !login && (f.private || r.Method != "GET"), s == nil && r.Method != "PUT":
			return 404, nil
		case r.Method == "GET":
			return 200, *s.data
		case r.Method == "DELETE":
			f.dirs[dir] = slices.Delete(f.dirs[dir], i, i+1)
			return 204, nil
		case s != nil:
			return 409, nil
		}
		f.add(dir, name, body)
		return 201, nil
	}
	if name, ok := strings.CutPrefix(path, project+"/releases/latest/download/"); ok {
		path = project + "/releases/download/" + f.latest + "/" + name
	}
	if rest, ok := strings.CutPrefix(path, project+"/releases/download/"); ok {
		dir, name, _ := strings.Cut(rest, "/")
		if _, s := f.find(dir, func(s stored) bool { return s.name == name }); s != nil {
			return 200, *s.data
		}
		return 404, nil
	}
	if !login {
		return 401, nil
	}
	if rest, ok := strings.CutPrefix(path, "/api/v1/packages/me/generic/tool/"); ok {
		var all []map[string]any
		for _, s := range f.dirs[strings.TrimSuffix(rest, "/files")] {
			all = append(all, map[string]any{"name": s.name})
		}
		if all == nil {
			return 404, nil
		}
		return 200, all
	}
	return f.github(r, strings.TrimPrefix(path, "/api/repos"+project), body)
}

func (f *forge) github(r *http.Request, path string, body []byte) (int, any) {
	var in struct {
		Tag    string `json:"tag_name"`
		Latest string `json:"make_latest"`
	}
	if r.Header.Get("Content-Type") != "application/octet-stream" {
		json.Unmarshal(body, &in)
	}
	release := func(tag string) any {
		assets := []map[string]any{}
		for _, s := range f.dirs[tag] {
			assets = append(assets, map[string]any{"name": s.name})
		}
		return map[string]any{"id": slices.Index(f.releases, tag), "tag_name": tag, "assets": assets, "upload_url": f.URL + "/api/repos" + project + "/upload/" + tag + "{?name,label}"}
	}
	byID := func(id string) (string, int, *stored) {
		for dir := range f.dirs {
			if i, s := f.find(dir, func(s stored) bool { return s.id == id }); s != nil {
				return dir, i, s
			}
		}
		return "", 0, nil
	}
	switch rest, ok := "", false; {
	case path == "/releases/latest":
		if f.latest == "" {
			return 404, nil
		}
		return 200, release(f.latest)
	case path == "/releases" && r.Method == "GET":
		page, _ := strconv.Atoi(r.URL.Query().Get("page"))
		all := []any{}
		for i := len(f.releases) - 1 - (page-1)*100; i >= 0 && len(all) < 100; i-- {
			all = append(all, release(f.releases[i]))
		}
		return 200, all
	case path == "/releases":
		if f.dirs[in.Tag] != nil {
			return 422, nil
		}
		f.dirs[in.Tag] = []stored{}
		f.releases = append(f.releases, in.Tag)
		if in.Latest != "false" {
			f.latest = in.Tag
		}
		return 201, release(in.Tag)
	case cut(path, "/releases/tags/", &rest, &ok):
		if f.dirs[rest] == nil {
			return 404, nil
		}
		return 200, release(rest)
	case cut(path, "/upload/", &rest, &ok):
		name := r.URL.Query().Get("name")
		if _, s := f.find(rest, func(s stored) bool { return s.name == name }); s != nil {
			return 422, nil
		}
		f.add(rest, name, body)
		return 201, map[string]any{}
	case cut(path, "/releases/assets/", &rest, &ok):
		dir, i, s := byID(rest)
		if s == nil {
			return 404, nil
		}
		if r.Method == "DELETE" {
			f.dirs[dir] = slices.Delete(f.dirs[dir], i, i+1)
			return 204, nil
		}
		if r.Header.Get("Accept") != "application/octet-stream" {
			return 200, map[string]any{"id": s.id}
		}
		return 200, *s.data
	case cut(path, "/releases/", &rest, &ok):
		n, _ := strconv.Atoi(strings.TrimSuffix(rest, "/assets"))
		if r.Method == "PATCH" {
			if semver.Prerelease(f.releases[n]) != "" {
				return 422, nil
			}
			f.latest = f.releases[n]
			return 200, nil
		}
		page, _ := strconv.Atoi(r.URL.Query().Get("page"))
		list := f.dirs[f.releases[n]]
		all := []map[string]any{}
		for _, s := range list[min(len(list), (page-1)*100):min(len(list), page*100)] {
			id, _ := strconv.Atoi(s.id)
			all = append(all, map[string]any{"id": id, "name": s.name})
		}
		return 200, all
	}
	return 404, nil
}

func cut(path, prefix string, rest *string, ok *bool) bool {
	*rest, *ok = strings.CutPrefix(path, prefix)
	return *ok
}

// kill makes the nth write from now fail, and returns how many there were.
func (f *forge) kill(n int, after bool) int {
	f.Lock()
	defer f.Unlock()
	seen := f.writes
	f.writes, f.dieAt, f.dieAfter = 0, n, after
	return seen
}

// swap changes a stored file behind everyone's back.
func (f *forge) swap(dir, name string, b []byte) {
	f.Lock()
	defer f.Unlock()
	_, s := f.find(dir, func(s stored) bool { return s.name == name })
	*s.data = b
}

func (f *forge) read(dir, name string) []byte {
	f.Lock()
	defer f.Unlock()
	_, s := f.find(dir, func(s stored) bool { return s.name == name })
	return *s.data
}

// reader is what any TUF client does with a release: check the list, and
// fetch the highest version that isn't a prerelease.
type reader struct{ lists, files, root, token, dir string }

func (r *reader) RoundTrip(q *http.Request) (*http.Response, error) {
	if r.token != "" {
		q = q.Clone(q.Context())
		q.Header.Set("Authorization", "token "+r.token)
	}
	return http.DefaultTransport.RoundTrip(q)
}

func (r *reader) list() (*updater.Updater, error) {
	root, err := os.ReadFile(r.root)
	if err != nil {
		return nil, err
	}
	cfg, err := config.New(r.lists, root)
	if err != nil {
		return nil, err
	}
	cfg.RemoteTargetsURL, cfg.PrefixTargetsWithHash = r.files, false
	cfg.LocalMetadataDir, cfg.LocalTargetsDir = r.dir, r.dir
	if err := cfg.SetDefaultFetcherHTTPClient(&http.Client{Transport: r}); err != nil {
		return nil, err
	}
	up, err := updater.New(cfg)
	if err != nil {
		return nil, err
	}
	return up, up.Refresh()
}

func (r *reader) latest() (string, error) {
	up, err := r.list()
	if err != nil {
		return "", err
	}
	best, file := "", (*metadata.TargetFiles)(nil)
	for name, f := range up.GetTopLevelTargets() {
		if strings.HasSuffix(name, "/SHA256SUMS") {
			continue
		}
		if v, _, _ := strings.Cut(name, "/"); semver.Prerelease(v) == "" && (best == "" || semver.Compare(v, best) > 0) {
			best, file = v, f
			file.Path = name
		}
	}
	if file == nil {
		return "", errors.New("no version")
	}
	_, b, err := up.DownloadTarget(file, filepath.Join(r.dir, "file"), "")
	return string(b), err
}

// With READ_URL set, the test program reads a release from a real server.
// READ_LISTS is where the metadata is, if it isn't in tuf/ there.
func TestMain(m *testing.M) {
	retryGap = time.Millisecond
	if url := os.Getenv("READ_URL"); url != "" {
		got, err := (&reader{cmp.Or(os.Getenv("READ_LISTS"), url+"/"+metadataDir), url, os.Getenv("READ_ROOT"), os.Getenv("READ_TOKEN"), os.Getenv("READ_DIR")}).latest()
		if err != nil {
			fmt.Println(err)
			os.Exit(1)
		}
		fmt.Print(got)
		return
	}
	os.Exit(m.Run())
}

// world is one program: its forge, its keys and somebody who reads its releases.
type world struct {
	*testing.T
	f                *forge
	dir, roots, keys string
	key, file, got   string
	reader           *reader
}

func newWorld(t *testing.T, kind string, private bool) *world {
	d := t.TempDir()
	w := &world{T: t, f: newForge(t, kind, private), dir: d, roots: d + "/ci/releaser", keys: d + "/keys", file: "tool-linux-amd64"}
	w.ok(initRoot(w.roots, w.keys))
	w.key = w.keys + "/release.key"
	w.reader = w.newReader("r1")
	return w
}

func (w *world) newReader(name string) *reader {
	files := w.f.URL + "/api/packages/me/generic/tool"
	lists := files + "/" + metadataDir
	if w.f.kind == "github" {
		files, lists = w.f.URL+project+"/releases/download", w.f.URL+project+"/releases/latest/download"
	}
	r := &reader{lists: lists, files: files, root: w.dir + "/" + name + ".root.json", dir: w.dir + "/" + name}
	b, err := os.ReadFile(w.roots + "/1.root.json")
	w.ok(err)
	w.ok(os.WriteFile(r.root, b, 0o644))
	if w.f.private {
		r.token = "good"
	}
	return r
}

func (w *world) ok(err error) {
	w.Helper()
	if err != nil {
		w.Fatal(err)
	}
}

func (w *world) fails(err error, why string) {
	w.Helper()
	if err == nil || !strings.Contains(err.Error(), why) {
		w.Fatalf("want an error with %q, got %v", why, err)
	}
}

func (w *world) publisher() *publisher {
	w.Helper()
	b, err := os.ReadFile(w.key)
	w.ok(err)
	p, err := newPublisher(w.place(), string(b), w.roots)
	w.ok(err)
	p.say = func(string, ...any) {}
	return p
}

func (w *world) place() place {
	to := "github"
	if w.f.kind == "packages" {
		to = w.f.URL + "/api/packages/me/generic/tool"
	}
	p, err := newPlace(to, func(name string) string {
		return map[string]string{"GITHUB_TOKEN": "good", "RELEASER_TOKEN": "good", "GITHUB_API_URL": w.f.URL + "/api", "GITHUB_REPOSITORY": project[1:]}[name]
	})
	w.ok(err)
	return p
}

func (w *world) dist(content string) string {
	d, err := os.MkdirTemp(w.dir, "dist")
	w.ok(err)
	w.ok(os.WriteFile(d+"/"+w.file, []byte(content), 0o644))
	return d
}

func (w *world) publish(v string) { w.Helper(); w.ok(w.publisher().publish(v, w.dist("body "+v))) }

// update reads the latest release. On an error, what was read before stays.
func (w *world) update() error {
	got, err := w.reader.latest()
	if err == nil {
		w.got = got
	}
	return err
}

func (w *world) has(content string) {
	w.Helper()
	if w.got != content {
		w.Fatalf("has %q, want %q", w.got, content)
	}
}

func everyForge(t *testing.T, test func(*world)) {
	for name, private := range map[string]bool{"github": false, "packages": false, "packages private": true} {
		kind, _, _ := strings.Cut(name, " ")
		t.Run(name, func(t *testing.T) { t.Parallel(); test(newWorld(t, kind, private)) })
	}
}

func TestReleasesReachReaders(t *testing.T) {
	t.Parallel()
	everyForge(t, func(w *world) {
		for _, v := range []string{"v1.0.0", "v1.1.0", "v1.10.0", "v1.9.0"} {
			w.publish(v)
			w.ok(w.update())
		}
		w.has("body v1.10.0")
		w.ok(w.publisher().publish("v2.0.0-rc1", w.dist("candidate")))
		w.ok(w.update())
		w.has("body v1.10.0")
		w.ok(w.publisher().withdraw("v1.10.0"))
		w.ok(w.update())
		w.has("body v1.9.0")
	})
}

func TestPrivateProjectNeedsItsToken(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "packages", true)
	w.publish("v1.0.0")
	w.reader.token = ""
	w.fails(w.update(), "404")
	w.has("")
}

func TestTamperedFileIsRefused(t *testing.T) {
	t.Parallel()
	everyForge(t, func(w *world) {
		w.publish("v1.0.0")
		w.ok(w.update())
		w.publish("v1.1.0")
		w.f.swap("v1.1.0", w.file, []byte("evil v1.1.0"))
		w.fails(w.update(), "hash")
		w.has("body v1.0.0")
		w.publish("v1.1.0") // running the release again puts the right file back
		w.ok(w.update())
		w.has("body v1.1.0")
	})
}

func TestPublishedVersionNeverChanges(t *testing.T) {
	t.Parallel()
	everyForge(t, func(w *world) {
		w.publish("v1.0.0")
		w.publish("v1.0.0")
		w.fails(w.publisher().publish("v1.0.0", w.dist("other")), "use a new version")
		w.ok(w.update())
		w.has("body v1.0.0")
	})
}

func TestOldListIsRefused(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "packages", false)
	w.publish("v1.0.0")
	old := w.f.read(metadataDir, "timestamp.json")
	w.publish("v1.1.0")
	w.ok(w.update())
	w.f.swap(metadataDir, "timestamp.json", old)
	w.fails(w.update(), "version")
	w.has("body v1.1.0")
}

func TestExpiredListIsRefusedAndRenewed(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "packages", false)
	w.publish("v1.0.0")
	p := w.publisher()
	ts, err := metadata.Timestamp().FromBytes(w.f.read(metadataDir, "timestamp.json"))
	w.ok(err)
	ts.Signed.Expires = time.Now().Add(-time.Hour)
	b, err := signed(p, metadata.TIMESTAMP, ts)
	w.ok(err)
	w.f.swap(metadataDir, "timestamp.json", b)
	w.fails(w.update(), "expired")
	w.ok(p.renew(2 * listLife))
	w.ok(w.update())
	w.has("body v1.0.0")
}

// listDir is where readers find the list.
func (w *world) listDir() string {
	if w.f.kind == "github" {
		return w.f.latest
	}
	return metadataDir
}

// forge publishes an evil list, the way someone with only the key and a way in would.
func (w *world) forge(thief *publisher, number int64) {
	list := metadata.Targets(time.Now().Add(listLife))
	list.Signed.Version = number
	snap := metadata.Snapshot(time.Now().Add(listLife))
	snap.Signed.Version = number
	snap.Signed.Meta["targets.json"] = metadata.MetaFile(number)
	ts := metadata.Timestamp(time.Now().Add(listLife))
	ts.Signed.Version = number
	ts.Signed.Meta["snapshot.json"] = metadata.MetaFile(number)
	for name, sign := range map[string]func() ([]byte, error){
		fmt.Sprintf("%d.targets.json", number):  func() ([]byte, error) { return signed(thief, metadata.TARGETS, list) },
		fmt.Sprintf("%d.snapshot.json", number): func() ([]byte, error) { return signed(thief, metadata.SNAPSHOT, snap) },
		"timestamp.json":                        func() ([]byte, error) { return signed(thief, metadata.TIMESTAMP, ts) },
	} {
		b, err := sign()
		w.ok(err)
		if name == "timestamp.json" {
			w.f.swap(w.listDir(), name, b)
			continue
		}
		w.ok(thief.lists.create(name, b))
	}
	w.ok(thief.place.done(thief.lists))
}

func TestStolenKeyCantUseUpTheNumbers(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "packages", false)
	w.publish("v1.0.0")
	thief := w.publisher()
	w.ok(thief.publish("v1.0.0", w.dist("body v1.0.0")))
	w.forge(thief, math.MaxInt64-1)
	w.fails(w.update(), "no version") // but the reader now remembers that number
	w.key = w.dir + "/new.key"
	w.ok(rotate(w.roots, w.keys+"/root.key", w.key, ""))
	w.publish("v1.0.1")
	w.ok(w.update())
	w.has("body v1.0.1")
}

func TestStolenReleaseKey(t *testing.T) {
	t.Parallel()
	everyForge(t, func(w *world) {
		w.publish("v1.0.0")
		w.ok(w.update())
		late := w.newReader("r2") // hears nothing until after the theft

		thief := w.publisher()
		w.ok(thief.publish("v9.0.0", w.dist("evil")))
		w.ok(w.update()) // the thief does reach readers until the key is replaced
		w.has("evil")

		w.key = w.dir + "/new.key"
		w.ok(rotate(w.roots, w.keys+"/root-spare.key", w.key, ""))
		w.publish("v1.0.1")
		w.ok(w.update())
		w.has("body v1.0.1")
		w.reader = late
		w.ok(w.update())
		w.has("body v1.0.1")

		// The old key signs a higher list, and points readers at it.
		for i, number := range []int64{50, math.MaxInt64 - 1} {
			w.forge(thief, number)
			w.fails(w.update(), "")
			w.has(fmt.Sprintf("body v1.0.%d", i+1))
			w.publish(fmt.Sprintf("v1.0.%d", i+1)) // already published: only repairs the list
			w.ok(w.update())
			w.publish(fmt.Sprintf("v1.0.%d", i+2))
			w.ok(w.update())
			w.has(fmt.Sprintf("body v1.0.%d", i+2))
		}

		old, _ := os.ReadFile(w.keys + "/release.key")
		_, err := newPublisher(thief.place, string(old), w.roots)
		w.fails(err, "isn't the one")
	})
}

func TestLostRootKeyIsReplaced(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "packages", false)
	w.publish("v1.0.0")
	w.key = w.dir + "/r2.key"
	w.ok(rotate(w.roots, w.keys+"/root-spare.key", w.key, w.dir+"/root-new.key"))
	w.fails(rotate(w.roots, w.keys+"/root.key", w.dir+"/x.key", ""), "not a root key")
	w.key = w.dir + "/r3.key"
	w.ok(rotate(w.roots, w.dir+"/root-new.key", w.key, ""))
	w.publish("v1.1.0")
	w.ok(w.update())
	w.has("body v1.1.0")
}

// On GitHub the workflow runs one release job at a time.
func TestReleasesAtOnceAreAllKept(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "packages", false)
	{
		var wg sync.WaitGroup
		errs := make([]error, 5)
		for i := range errs {
			p, d, v := w.publisher(), w.dist(fmt.Sprintf("body v1.%d.0", i)), fmt.Sprintf("v1.%d.0", i)
			wg.Go(func() { errs[i] = p.publish(v, d) })
		}
		wg.Wait()
		for _, err := range errs {
			w.ok(err)
		}
		up, err := w.reader.list()
		w.ok(err)
		if n := len(up.GetTopLevelTargets()); n != len(errs) {
			w.Fatalf("%d of %d releases on the list", n, len(errs))
		}
	}
}

// A release job can die at any point. Readers must keep a version, and running
// the job again must finish it.
func TestReleaseJobDiesAtEveryWrite(t *testing.T) {
	t.Parallel()
	for kind, writes := range map[string]int{"github": 7, "packages": 5} {
		for _, after := range []bool{false, true} {
			for at := 1; at <= writes; at++ {
				t.Run(fmt.Sprintf("%s after=%v write %d", kind, after, at), func(t *testing.T) {
					t.Parallel()
					w := newWorld(t, kind, false)
					w.publish("v1.0.0")
					w.ok(w.update())
					w.f.kill(at, after)
					died := w.publisher().publish("v1.1.0", w.dist("body v1.1.0")) != nil
					if w.f.kill(0, false) < at {
						t.Fatal("a release makes fewer writes")
					}
					w.update() // may fail, but must not lose the version it had
					if !died {
						w.has("body v1.1.0")
					}
					if w.got != "body v1.0.0" && w.got != "body v1.1.0" {
						t.Fatalf("has %q", w.got)
					}
					w.publish("v1.1.0")
					w.ok(w.update())
					w.has("body v1.1.0")
				})
			}
		}
	}
}

func TestWithdrawingAgainFinishesTheJob(t *testing.T) {
	t.Parallel()
	everyForge(t, func(w *world) {
		w.publish("v1.0.0")
		w.publish("v1.1.0")
		w.f.kill(2, false) // the new list is there, but readers aren't pointed at it
		if w.publisher().withdraw("v1.1.0") == nil {
			t.Fatal("the job didn't notice")
		}
		w.f.kill(0, false)
		w.fails(w.publisher().withdraw("v1.1.0"), "isn't on the list")
		w.ok(w.update())
		w.has("body v1.0.0")
	})
}

func TestWithdrawnVersionStaysAway(t *testing.T) {
	t.Parallel()
	everyForge(t, func(w *world) {
		w.publish("v1.0.0")
		w.publish("v1.1.0")
		w.ok(w.publisher().withdraw("v1.1.0"))
		w.publish("v1.0.1") // the next list still remembers
		w.fails(w.publisher().publish("v1.1.0", w.dist("other")), "was withdrawn")
		w.publish("v1.1.1")
		w.ok(w.update())
		w.has("body v1.1.1")
	})
}

func TestOldListsAreCleanedUp(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "packages", false)
	for i := range keepLists + 10 {
		w.publish(fmt.Sprintf("v1.0.%d", i))
	}
	if n := len(w.f.dirs[metadataDir]); n > 2*keepLists+3 {
		t.Fatalf("%d metadata files", n)
	}
	w.ok(w.update())
	w.has(fmt.Sprintf("body v1.0.%d", keepLists+9))
}

func TestListMovesToTheLatestRelease(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "github", false)
	at := func(tag string) {
		t.Helper()
		if w.f.latest != tag {
			t.Fatalf("the latest release is %q, want %q", w.f.latest, tag)
		}
	}
	w.ok(w.publisher().renew(2 * listLife)) // nothing to renew yet
	w.publish("v1.0.0-rc1")
	at("")
	w.publish("v1.0.0-rc2")
	w.publish("v1.0.0")
	at("v1.0.0")
	if n := len(w.f.dirs["v1.0.0"]); n != 5 {
		t.Fatalf("%d files on the page, want the program and 4 for the list", n)
	}
	w.ok(w.update())
	w.publish("v1.1.0")
	w.publish("v1.0.1") // a fix for people on the old version
	w.publish("v2.0.0-rc1")
	at("v1.1.0")
	w.ok(w.publisher().renew(2 * listLife))
	w.ok(w.publisher().withdraw("v1.1.0"))
	at("v1.1.0")
	w.ok(w.update())
	w.has("body v1.0.1")
	up, err := w.reader.list()
	w.ok(err)
	if n := len(up.GetTopLevelTargets()); n != 5 {
		t.Fatalf("%d files on the list, want 5", n)
	}
}

// Someone can make a release by hand, which GitHub then calls the latest.
func TestReleaseMadeByHand(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "github", false)
	w.publish("v1.0.0")
	w.f.dirs["v3.0.0"], w.f.releases, w.f.latest = []stored{}, append(w.f.releases, "v3.0.0"), "v3.0.0"
	w.fails(w.update(), "404")
	w.ok(w.publisher().renew(0))
	w.ok(w.update())
	w.has("body v1.0.0")
}

func TestFilesCantTakeTheListsNames(t *testing.T) {
	t.Parallel()
	w := newWorld(t, "github", false)
	for _, name := range []string{"timestamp.json", "2.targets.json", "1.root.json"} {
		w.file = name
		w.fails(w.publisher().publish("v1.0.0", w.dist("x")), "TUF uses")
	}
}

func TestPlaces(t *testing.T) {
	t.Parallel()
	env := func(api string) func(string) string {
		return func(name string) string {
			if name == "GITHUB_API_URL" {
				return api
			}
			return "x"
		}
	}
	for to, ok := range map[string]bool{
		"github": true, "https://h/api/packages/me/generic/tool": true, "https://h/api/packages/me/generic/tool/": true,
		"http://127.0.0.1:1/api/packages/me/generic/tool": true, "http://h/api/packages/me/generic/tool": false,
		"": false, "releases": false, "https://h/api/packages/me/debian/tool": false, "https://h/api/packages/me/generic": false,
	} {
		if _, err := newPlace(to, env("https://api.github.com")); (err == nil) != ok {
			t.Errorf("%q: %v", to, err)
		}
	}
	if _, err := newPlace("github", env("https://h/api/v1")); err == nil {
		t.Error("github was accepted on Forgejo")
	}
}
