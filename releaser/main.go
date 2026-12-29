// Command releaser signs releases and publishes them.
package main

import (
	"errors"
	"flag"
	"fmt"
	"os"
	"strings"

	"github.com/BurntSushi/toml"
)

const usage = `releaser: sign a project's releases and publish them

Settings come from [releaser] in ci.toml.
  releaser init     make a program's keys and its first root file
  releaser publish  publish $CI_DIST as the tag in $GITHUB_REF_NAME
  releaser withdraw <version>  take a version back
  releaser renew    sign the list again if it expires soon
  releaser rotate   replace a lost or stolen key
`

func main() {
	if len(os.Args) < 2 {
		fmt.Fprint(os.Stderr, usage)
		os.Exit(2)
	}
	if err := command(os.Args[1], os.Args[2:]); err != nil {
		fmt.Fprintln(os.Stderr, "releaser:", err)
		os.Exit(1)
	}
}

func command(name string, args []string) error {
	fs := flag.NewFlagSet("releaser "+name, flag.ExitOnError)
	switch name {
	case "init":
		keys := fs.String("keys", "", "new folder for the private keys, outside the project")
		fs.Parse(args)
		c, err := readProject()
		if err != nil {
			return err
		}
		if *keys == "" {
			return fmt.Errorf("say where to put the keys with -keys")
		}
		return initRoot(c.Roots, *keys)
	case "rotate":
		root := fs.String("root-key", "", "either root key")
		release := fs.String("release-key", "", "file to write the new release key to")
		spare := fs.String("new-root-key", "", "also replace the other root key, and write the new one here")
		fs.Parse(args)
		c, err := readProject()
		if err != nil {
			return err
		}
		if *root == "" || *release == "" {
			return fmt.Errorf("-root-key and -release-key are needed")
		}
		return rotate(c.Roots, *root, *release, *spare)
	case "publish", "withdraw", "renew":
		fs.Parse(args)
		if name == "withdraw" && fs.NArg() != 1 {
			return fmt.Errorf("say which version")
		}
		all, err := fromJob()
		if err != nil {
			return err
		}
		// Every place gets its turn: one that is down must not hold up the rest.
		var errs []error
		for _, p := range all {
			switch name {
			case "publish":
				err = p.publish(os.Getenv("GITHUB_REF_NAME"), os.Getenv("CI_DIST"))
			case "withdraw":
				err = p.withdraw(fs.Arg(0))
			case "renew":
				err = p.renew(listLife / 2)
			}
			errs = append(errs, err)
		}
		return errors.Join(errs...)
	}
	fmt.Fprint(os.Stderr, usage)
	return fmt.Errorf("unknown command %q", name)
}

type settings struct {
	Roots string   `toml:"roots"` // folder with the root files
	To    []string `toml:"to"`    // where releases go; see newPlace
}

func readProject() (*settings, error) {
	var c struct {
		Releaser settings `toml:"releaser"`
	}
	if _, err := toml.DecodeFile("ci.toml", &c); err != nil {
		return nil, err
	}
	if c.Releaser.Roots == "" {
		return nil, fmt.Errorf(`ci.toml needs [releaser] with roots = "ci/releaser"`)
	}
	// A public project keeps a private address out of ci.toml this way.
	if to := strings.Fields(os.Getenv("RELEASER_TO")); len(to) > 0 {
		c.Releaser.To = to
	}
	if len(c.Releaser.To) == 0 {
		c.Releaser.To = []string{"github"}
	}
	return &c.Releaser, nil
}

func fromJob() ([]*publisher, error) {
	c, err := readProject()
	if err != nil {
		return nil, err
	}
	if os.Getenv("RELEASER_KEY") == "" {
		return nil, errors.New("RELEASER_KEY isn't set")
	}
	var all []*publisher
	for _, to := range c.To {
		s, err := newPlace(to, os.Getenv)
		if err != nil {
			return nil, err
		}
		p, err := newPublisher(s, os.Getenv("RELEASER_KEY"), c.Roots)
		if err != nil {
			return nil, err
		}
		all = append(all, p)
	}
	return all, nil
}
