# Release format

`releaser` publishes a [TUF](https://theupdateframework.io) repository. The [TUF specification](https://theupdateframework.github.io/specification/latest/) defines the files, the signatures and how to check them. Read releases with an existing TUF client, such as [go-tuf](https://github.com/theupdateframework/go-tuf) or [python-tuf](https://github.com/theupdateframework/python-tuf).

TUF leaves these choices to us:

| Choice | Ours |
|---|---|
| Metadata on GitHub | `https://github.com/<owner>/<project>/releases/latest/download/` |
| Files on GitHub | `https://github.com/<owner>/<project>/releases/download/` |
| In a package repository | Both under its address, with the metadata in `tuf/` |
| Target names | `<version>/<file>`, such as `v1.2.3/tool-linux-amd64.tar.gz` |
| Hash prefixes on target files | None. Turn them off in the client (`PrefixTargetsWithHash = false` in go-tuf) |
| First root file | `1.root.json` in the project's repository |

A TUF client checks files. Which version to install is up to the program that uses it:

- The newest version is the highest one in the list. Skip versions like `v1.2.3-rc1` unless you want prereleases.
- Compare a file's sha256 as well as its version. After a stolen key is replaced, a version can come out again with other files.
- Don't go back to a version that the current list doesn't have.
