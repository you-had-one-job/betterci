package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

var errExists = errors.New("another job got in first")

type file struct {
	name string
	id   string // what the server needs to find, replace or remove it
}

// folder holds files with unique names.
type folder interface {
	list() ([]file, error)
	get(file) ([]byte, error)
	// create fails with errExists if there is a file of that name.
	create(name string, data []byte) error
	// replace fails with errExists if the file isn't the one that was listed.
	replace(old file, data []byte) error
	remove(file) error
}

// place is where a program's releases go.
type place interface {
	version(tag string) (folder, error)
	// metadata says where the metadata is, and where to put it when a version is
	// published. There is no version when the list is only edited. Both are nil
	// if nothing was ever published.
	metadata(version string) (from, to folder, err error)
	// done is called once the metadata in a folder is complete.
	done(folder) error
}

// newPlace takes "github", or the address of a Forgejo package repository:
// https://host/api/packages/owner/generic/program.
func newPlace(to string, getenv func(string) string) (place, error) {
	if to == "github" {
		for _, name := range []string{"GITHUB_TOKEN", "GITHUB_API_URL", "GITHUB_REPOSITORY"} {
			if getenv(name) == "" {
				return nil, fmt.Errorf("%s isn't set", name)
			}
		}
		api := strings.TrimSuffix(getenv("GITHUB_API_URL"), "/")
		if strings.HasSuffix(api, "/api/v1") {
			return nil, errors.New(`"github" only works on GitHub; on Forgejo, set to = ["https://host/api/packages/owner/generic/program"]`)
		}
		return &github{newClient(getenv("GITHUB_TOKEN")), api + "/repos/" + getenv("GITHUB_REPOSITORY")}, nil
	}
	host, path, ok := strings.Cut(strings.TrimSuffix(to, "/"), "/api/packages/")
	parts := strings.Split(path, "/")
	if !ok || len(parts) != 3 || parts[1] != "generic" {
		return nil, fmt.Errorf("%q is neither github nor https://host/api/packages/owner/generic/program", to)
	}
	at, err := url.Parse(host)
	if err != nil {
		return nil, err
	}
	if at.Scheme != "https" && at.Hostname() != "127.0.0.1" {
		return nil, fmt.Errorf("%q must start with https://, or the token could be read on the way", to)
	}
	if getenv("RELEASER_TOKEN") == "" {
		return nil, errors.New("RELEASER_TOKEN isn't set; it must be able to write packages")
	}
	return &packages{newClient(getenv("RELEASER_TOKEN")), host + "/api/packages/" + path, host + "/api/v1/packages/" + path}, nil
}

type client struct {
	token string
	http  *http.Client
}

func newClient(token string) client {
	return client{token, &http.Client{Timeout: 10 * time.Minute}}
}

type httpError struct {
	code int
	msg  string
}

func (e *httpError) Error() string { return e.msg }

func isCode(err error, codes ...int) bool {
	var h *httpError
	if errors.As(err, &h) {
		for _, c := range codes {
			if h.code == c {
				return true
			}
		}
	}
	return false
}

var retryGap = time.Second

// do makes one request, and repeats it after a server error if that's harmless.
func (c client) do(method, u string, in, out any) error {
	for try := 1; ; try++ {
		err := c.once(method, u, in, out)
		var h *httpError
		if method == "POST" || method == "PUT" || try == 4 || !errors.As(err, &h) || h.code < 500 {
			return err
		}
		time.Sleep(time.Duration(try) * retryGap)
	}
}

// once sends in, as it is if it's bytes and as JSON otherwise, and reads the
// answer into out the same way.
func (c client) once(method, u string, in, out any) error {
	body, raw := in.([]byte)
	if !raw && in != nil {
		var err error
		if body, err = json.Marshal(in); err != nil {
			return err
		}
	}
	req, err := http.NewRequest(method, u, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "token "+c.token)
	if raw {
		req.Header.Set("Content-Type", "application/octet-stream")
	}
	bytesOut, wantBytes := out.(*[]byte)
	if wantBytes {
		// GitHub describes the file in JSON unless it's asked in just this way.
		req.Header.Set("Accept", "application/octet-stream")
	}
	res, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	b, err := io.ReadAll(res.Body)
	if err != nil {
		return err
	}
	if res.StatusCode >= 300 {
		return &httpError{res.StatusCode, fmt.Sprintf("%s %s: %s %.200s", method, u, res.Status, b)}
	}
	if wantBytes {
		*bytesOut = b
		return nil
	}
	if out != nil {
		return json.Unmarshal(b, out)
	}
	return nil
}

// packages is a program in Forgejo's generic package registry.
type packages struct {
	client
	files, api string
}

func (p *packages) version(tag string) (folder, error) { return &packageFolder{p, tag}, nil }
func (p *packages) done(folder) error                  { return nil }
func (p *packages) metadata(string) (from, to folder, err error) {
	f := &packageFolder{p, metadataDir}
	return f, f, nil
}

type packageFolder struct {
	*packages
	tag string
}

func (p *packageFolder) at(name string) string {
	return p.files + "/" + url.PathEscape(p.tag) + "/" + url.PathEscape(name)
}

func (p *packageFolder) list() ([]file, error) {
	var got []struct{ Name string }
	err := p.do("GET", p.api+"/"+url.PathEscape(p.tag)+"/files", nil, &got)
	if isCode(err, 404) {
		return nil, nil // the first upload makes the version
	}
	var all []file
	for _, f := range got {
		all = append(all, file{name: f.Name})
	}
	return all, err
}

func (p *packageFolder) get(f file) ([]byte, error) {
	var b []byte
	return b, p.do("GET", p.at(f.name), nil, &b)
}

func (p *packageFolder) create(name string, data []byte) error {
	err := p.do("PUT", p.at(name), data, nil)
	if isCode(err, 409) {
		return fmt.Errorf("%s: %w", name, errExists)
	}
	return err
}

// The registry can't overwrite a file, so it's missing for a moment.
func (p *packageFolder) replace(old file, data []byte) error {
	if err := p.remove(old); err != nil {
		return err
	}
	return p.create(old.name, data)
}

func (p *packageFolder) remove(f file) error {
	err := p.do("DELETE", p.at(f.name), nil, nil)
	if isCode(err, 404) {
		return nil
	}
	return err
}
