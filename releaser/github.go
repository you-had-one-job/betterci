package main

import (
	"fmt"
	"net/url"
	"strconv"
	"strings"

	"github.com/theupdateframework/go-tuf/v2/metadata"
	"golang.org/x/mod/semver"
)

// github keeps a version's files on its release page. The metadata is on the
// page of the latest release.
type github struct {
	client
	repo string // its API address
}

type release struct {
	ID     int64
	Tag    string `json:"tag_name"`
	Upload string `json:"upload_url"`
	Assets []struct{ Name string }
}

func (g *github) version(tag string) (folder, error) {
	var rel release
	at := g.repo + "/releases/tags/" + url.PathEscape(tag)
	err := g.do("GET", at, nil, &rel)
	if isCode(err, 404) {
		in := map[string]any{"tag_name": tag, "name": tag, "prerelease": isPrerelease(tag), "generate_release_notes": true, "make_latest": "false"}
		if err = g.do("POST", g.repo+"/releases", in, &rel); err != nil && g.do("GET", at, nil, &rel) == nil {
			err = nil // another job made it
		}
	}
	return g.page(&rel), err
}

func (g *github) page(r *release) *releasePage {
	upload, _, _ := strings.Cut(r.Upload, "{")
	return &releasePage{g, r.Tag, fmt.Sprintf("%s/releases/%d", g.repo, r.ID), upload}
}

type releasePage struct {
	*github
	tag, self, upload string
}

func (r *releasePage) list() ([]file, error) {
	var all []file
	for page := 1; ; page++ {
		var got []struct {
			ID   int64
			Name string
		}
		if err := r.do("GET", fmt.Sprintf("%s/assets?per_page=100&page=%d", r.self, page), nil, &got); err != nil {
			return nil, err
		}
		for _, a := range got {
			all = append(all, file{a.Name, strconv.FormatInt(a.ID, 10)})
		}
		if len(got) < 100 {
			return all, nil
		}
	}
}

func (r *releasePage) at(f file) string { return r.repo + "/releases/assets/" + f.id }

func (r *releasePage) get(f file) ([]byte, error) {
	var b []byte
	return b, r.do("GET", r.at(f), nil, &b)
}

func (r *releasePage) create(name string, data []byte) error {
	err := r.do("POST", r.upload+"?name="+url.QueryEscape(name), data, nil)
	if isCode(err, 422) {
		return fmt.Errorf("%s: %w", name, errExists)
	}
	return err
}

func (r *releasePage) replace(old file, data []byte) error {
	if err := r.remove(old); err != nil {
		return err
	}
	return r.create(old.name, data)
}

func (r *releasePage) remove(f file) error {
	err := r.do("DELETE", r.at(f), nil, nil)
	if isCode(err, 404) {
		return nil
	}
	return err
}

// latestList finds the release that has the newest list. Releases come newest first.
func (g *github) latestList() (*release, error) {
	for page := 1; ; page++ {
		var got []release
		if err := g.do("GET", fmt.Sprintf("%s/releases?per_page=100&page=%d", g.repo, page), nil, &got); err != nil {
			return nil, err
		}
		var best *release
		var top int64
		for i, r := range got {
			for _, a := range r.Assets {
				v, ok := versioned(a.Name, metadata.TARGETS)
				if ok && (v > top || v == top && semver.Compare(r.Tag, best.Tag) > 0) {
					best, top = &got[i], v
				}
			}
		}
		if best != nil || len(got) < 100 {
			return best, nil
		}
	}
}

// metadata moves the list to a new version's page, unless the version is a
// prerelease or an older one: "latest" can't point at those.
func (g *github) metadata(version string) (from, to folder, err error) {
	has, err := g.latestList()
	if err != nil {
		return nil, nil, err
	}
	if has != nil {
		from = g.page(has)
		if version == "" || isPrerelease(version) || !isPrerelease(has.Tag) && semver.Compare(version, has.Tag) <= 0 {
			return from, from, nil
		}
	}
	if version == "" {
		return nil, nil, nil
	}
	to, err = g.version(version)
	return from, to, err
}

// done makes the page with the new list the latest release, which is where readers look.
func (g *github) done(lists folder) error {
	r := lists.(*releasePage)
	if isPrerelease(r.tag) {
		return nil
	}
	var now release
	if err := g.do("GET", g.repo+"/releases/latest", nil, &now); err == nil && now.Tag == r.tag {
		return nil
	} else if err != nil && !isCode(err, 404) {
		return err
	}
	return g.do("PATCH", r.self, map[string]string{"make_latest": "true"}, nil)
}
