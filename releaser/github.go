package main

import (
	"errors"
	"fmt"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// pagesBranch is the branch that GitHub Pages is served from. A project's own
// site can share it.
const pagesBranch = "gh-pages"

// github keeps a version's files on its release page, and the metadata on the
// project's GitHub Pages site.
type github struct {
	client
	repo string // its API address
}

func (g *github) version(tag string) (folder, error) {
	var rel struct {
		ID     int64
		Upload string `json:"upload_url"`
	}
	at := g.repo + "/releases/tags/" + url.PathEscape(tag)
	err := g.do("GET", at, nil, &rel)
	if isCode(err, 404) {
		in := map[string]any{"tag_name": tag, "name": tag, "prerelease": isPrerelease(tag), "generate_release_notes": true}
		if err = g.do("POST", g.repo+"/releases", in, &rel); err != nil && g.do("GET", at, nil, &rel) == nil {
			err = nil // another job made it
		}
	}
	upload, _, _ := strings.Cut(rel.Upload, "{")
	return &releasePage{g, fmt.Sprintf("%s/releases/%d/assets", g.repo, rel.ID), upload}, err
}

type releasePage struct {
	*github
	assets, upload string
}

func (r *releasePage) list() ([]file, error) {
	var all []file
	for page := 1; ; page++ {
		var got []struct {
			ID   int64
			Name string
		}
		if err := r.do("GET", fmt.Sprintf("%s?per_page=100&page=%d", r.assets, page), nil, &got); err != nil {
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

func (g *github) metadata() (folder, error) {
	err := g.do("GET", g.repo+"/git/ref/heads/"+pagesBranch, nil, nil)
	if !isCode(err, 404) {
		return &pagesFolder{g}, err
	}
	// Start the branch without the project's history. .nojekyll serves files as they are.
	var tree, commit struct{ SHA string }
	entry := map[string]string{"path": ".nojekyll", "mode": "100644", "type": "blob", "content": "\n"}
	if err := g.do("POST", g.repo+"/git/trees", map[string]any{"tree": []any{entry}}, &tree); err != nil {
		return nil, err
	}
	if err := g.do("POST", g.repo+"/git/commits", map[string]any{"message": "start the site", "tree": tree.SHA}, &commit); err != nil {
		return nil, err
	}
	err = g.do("POST", g.repo+"/git/refs", map[string]string{"ref": "refs/heads/" + pagesBranch, "sha": commit.SHA}, nil)
	if isCode(err, 422) {
		err = nil // another job made it
	}
	return &pagesFolder{g}, err
}

// done asks for a new site. GitHub takes that request even if Pages is off, so
// that has to be checked first.
func (g *github) done() error {
	err := g.do("GET", g.repo+"/pages", nil, nil)
	if isCode(err, 404) {
		return fmt.Errorf("GitHub Pages is off: in the project's settings, serve it from the branch %s, then run this again", pagesBranch)
	}
	if err != nil {
		return err
	}
	return g.do("POST", g.repo+"/pages/builds", nil, nil)
}

type pagesFolder struct{ *github }

func (p *pagesFolder) at(name string) string {
	return p.repo + "/contents/" + metadataDir + "/" + url.PathEscape(name)
}

func (p *pagesFolder) list() ([]file, error) {
	var got []struct{ Name, SHA string }
	err := p.do("GET", p.repo+"/contents/"+metadataDir+"?ref="+pagesBranch, nil, &got)
	if isCode(err, 404) {
		return nil, nil
	}
	var all []file
	for _, f := range got {
		all = append(all, file{f.Name, f.SHA})
	}
	return all, err
}

func (p *pagesFolder) get(f file) ([]byte, error) {
	var b []byte
	return b, p.do("GET", p.repo+"/git/blobs/"+f.id, nil, &b)
}

// write makes one commit. GitHub answers 409 when another commit came in
// between, which says nothing about this file, so that is tried again.
func (p *pagesFolder) write(method, name, verb, old string, data []byte) error {
	in := map[string]any{"message": verb + " " + name, "branch": pagesBranch}
	if method == "PUT" {
		in["content"] = data // JSON writes bytes as base64
	}
	if old != "" {
		in["sha"] = old
	}
	var err error
	for try := 0; try < 5; try++ {
		if err = p.do(method, p.at(name), in, nil); !isCode(err, 409) {
			break
		}
		time.Sleep(time.Duration(try+1) * retryGap)
	}
	if isCode(err, 409, 422) {
		return fmt.Errorf("%s: %w", name, errExists)
	}
	return err
}

var retryGap = 200 * time.Millisecond

func (p *pagesFolder) create(name string, data []byte) error {
	return p.write("PUT", name, "add", "", data)
}

func (p *pagesFolder) replace(old file, data []byte) error {
	return p.write("PUT", old.name, "update", old.id, data)
}

func (p *pagesFolder) remove(f file) error {
	err := p.write("DELETE", f.name, "remove", f.id, nil)
	if isCode(err, 404) || errors.Is(err, errExists) {
		return nil // somebody else did
	}
	return err
}
