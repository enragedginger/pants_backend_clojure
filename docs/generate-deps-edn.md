# generate-deps-edn Goal

`pants generate-deps-edn` writes a `deps.edn` for one resolve of your repository, so that the
Clojure CLI and editors that read `deps.edn` can load your code without knowing anything of
Pants.

## Quick Start

```bash
# For the default resolve, at the root of the repository
pants generate-deps-edn

# For another resolve
pants generate-deps-edn --resolve=java21
```

Then, at the root of the repository:

```bash
clj -M:nrepl        # an nREPL server; writes .nrepl-port
clj -M:test:nrepl   # the same, with the tests on the classpath
clj -M:rebel        # a Rebel Readline REPL
clojure -Spath      # the classpath the Clojure CLI makes of the file
```

Add `deps.edn` to `.gitignore`: it is generated, and it changes with the repository.

## What Is in the File

### Source paths (`:paths`, and `:extra-paths` of the `:test` alias)

The source roots of the resolve's Clojure code, as Pants has them (`[source]` in `pants.toml`;
see "Source roots" in the README), and the source roots of the `resources` targets that the
code depends on. Those of the tests, and of resources that only the tests depend on, are under
the `:test` alias.

```clojure
{:paths ["projects/example/project-a/resources"
         "projects/example/project-a/src"]
 :aliases {:test {:extra-paths ["projects/example/project-a/test"]}}}
```

A `resources` target belongs to no resolve. The ones in the file are those the resolve's
Clojure targets depend on, as Pants works dependencies out: named in a `BUILD` file, or the
`resources` directory beside a `src` or `test` directory, which this backend takes for a
dependency of the code there. Working that out means working out the dependencies of every
Clojure file of the resolve: Pants reads each file, and downloads the JARs of the declared
artifacts to see which namespaces they have. It keeps what it finds, so it is the first run
that takes a while in a large repository, and that needs the network.

The paths are written relative to the directory the file is in, which is where tools.deps
reads them from.

If a path is `"."` where you expected `"test"`, Pants has not been told of that source root,
and says so in a warning when the file is generated.

### Dependencies (`:deps`)

The artifacts that the resolve declares, its `jvm_artifact` targets, each at the version its
lockfile has, and its `clojure_git_dep` targets, each at its commit:

```clojure
{:deps {cheshire/cheshire {:mvn/version "5.13.0"}
        org.clojure/clojure {:mvn/version "1.12.3"}}}
```

- `exclusions` of a `jvm_artifact` are written as `:exclusions`. A whole group cannot be
  excluded in a `deps.edn`; such an exclusion is left out, with a warning.
- An artifact that is a JAR file of the repository (`jar=`) is written as `{:local/root "..."}`. So is
  the JAR of a `clojure_git_dep` that has `paths`, which a `deps.edn` cannot express.
- An artifact fetched from a URL (`url=`) is left out, with a warning: `deps.edn` has no
  coordinate for a JAR at a URL.
- An artifact whose name is not a symbol the Clojure reader accepts (an artifact id may begin
  with a digit in Maven, as in `org.webjars.npm:3d-force-graph`) is left out, with a warning:
  there is no way to write it, and one such name makes the whole file unreadable to the
  Clojure CLI.

**This is not a lockfile.** What the declared artifacts depend on is worked out by the Clojure
CLI, from the same POMs that Pants' resolver read. The two nearly always agree, and where they
do not the file cannot say so. Measured with the Clojure CLI 1.12.0.1530, comparing the JARs of
`clojure -Spath` with the JARs of the Pants lockfile:

| Resolve | JARs in the lockfile | `clojure -Spath` |
|---------|----------------------|------------------|
| This repository's `java17` (Clojure, cheshire, Guava, JUnit) | 17 | the same 17 |
| `io.github.clojure:tools.build` 0.10.11 and everything it brings | 65 | 65, one at another version (`plexus-utils` 3.4.1 for 3.3.1) |

To check your own, at the root of the repository, with the lockfile of your resolve in place
of `locks/jvm/java17.lock.jsonc` (the last line prints what differs, and nothing if nothing
does):

```bash
clojure -Spath | tr ':' '\n' | grep '\.jar$' | xargs -n1 basename | sort > clj-jars.txt
python3 - locks/jvm/java17.lock.jsonc <<'EOF' | diff - clj-jars.txt
import sys, tomllib
coords = [entry["coord"] for entry in tomllib.load(open(sys.argv[1], "rb"))["entries"]]
print("\n".join(sorted("-".join(filter(None, [c["artifact"], c["version"], c.get("classifier")])) + ".jar" for c in coords)))
EOF
```

Earlier versions of this goal wrote every JAR of the lockfile as a dependency of its own,
each with `:exclusions [*/*]`, and said that this pinned the classpath to the lockfile. It did
not. tools.deps has no exclusion that means "everything" (`*/*` is looked up as the name of a
library, and matches none), so it went on to work out dependencies for each of those JARs. And
a JAR named at the top loses what the library that brought it had said of it: cheshire's POM
leaves `jackson-databind` out of the Jackson modules it uses, and those modules, named at the
top, brought it back. That put three JARs on the classpath of the 17 above that Pants does not
have, and ten on the 65.

### Repositories (`:mvn/repos`)

Those of `[coursier].repos` in `pants.toml`:

```clojure
{:mvn/repos {"clojars" {:url "https://repo.clojars.org/"}
             "central" {:url "https://repo1.maven.org/maven2"}}}
```

A repository's name is `clojars` or `central` for those two, and otherwise made from its host
(`nexus-example-com`); a second one of a name gets a number (`central-1`). The Clojure CLI has
repositories of its own by the names `central` and `clojars`, and the ones here take their
place. A mirror is given the name `central` only when its host is `repo1.maven.org` or
`repo.maven.apache.org`, or has `maven-central` in it; a mirror at any other host
(`nexus.example.com/repository/maven-central/`) gets a name of its own, and the Clojure CLI then
asks its built-in `central` and `clojars` as well. Where those must not be asked, as behind a
firewall, name the mirror `central` in a `deps.edn` or `~/.clojure/deps.edn` of your own.

**Credentials are not written.** If a URL in `[coursier].repos` has a user and a password in
it (`https://user:secret@nexus.example.com/...`), the file has the URL without them, and the
goal says so. The Clojure CLI takes credentials from `~/.m2/settings.xml`: a `<server>` whose
`<id>` is the name the repository has in the file.

```xml
<settings>
  <servers>
    <server>
      <id>nexus-example-com</id>
      <username>user</username>
      <password>secret</password>
    </server>
  </servers>
</settings>
```

### Aliases (`:aliases`)

```clojure
{:aliases {:test {:extra-paths [...]}
           :nrepl {:extra-deps {nrepl/nrepl {:mvn/version "1.4.0"}}
                   :main-opts ["-m" "nrepl.cmdline"]}
           :rebel {:extra-deps {com.bhauman/rebel-readline {:mvn/version "0.1.4"}}
                   :main-opts ["-m" "rebel-readline.main"]}}}
```

The versions are those of `[nrepl].version` and `[rebel-repl].version`, so that `clj -M:nrepl`
starts the nREPL that `pants repl --shell=nrepl` would. `[nrepl].extra_artifacts` and
`[nrepl].middleware` are not in the file: they are each developer's choice, and an editor that
starts its REPL through the Clojure CLI adds its own.

## Options

- `--resolve=<name>`: the JVM resolve. Defaults to `[jvm].default_resolve`.
- `--output-path=<path>`: where to write the file, from the root of the repository. Defaults to
  `deps.edn`.
- `--overwrite`: write over a file at the output path that this goal did not generate.

### A `deps.edn` that is there already

A file this goal wrote begins with `;; Generated by Pants`, and is replaced when the goal is
run again. Any other file at the output path is taken for one written by hand, which a
project that is moving to Pants is likely to have. It is left as it is, and the goal stops and
says so. Then either write the generated file elsewhere (`--output-path`) or replace yours
(`--overwrite`).

## Working with Multiple Resolves

One `deps.edn` describes one resolve. The Clojure CLI reads the file named `deps.edn` in the
directory it is run in, and no other, so two resolves cannot both have their file at the root.

- Keep the file of the resolve you work in at the root, and generate again when you move to
  another: `pants generate-deps-edn --resolve=java21`.
- Or give each resolve a directory of its own, and run `clj` (or open your editor) there:

  ```bash
  pants generate-deps-edn --resolve=java17 --output-path=ide/java17/deps.edn
  pants generate-deps-edn --resolve=java21 --output-path=ide/java21/deps.edn
  cd ide/java21 && clj -M:nrepl
  ```

  The paths in such a file point out of its directory (`../../projects/...`). That works: tried
  with the Clojure CLI 1.12.0.1530, which loads the code and prints, for each path,
  `WARNING: Use of :paths external to the project has been deprecated`. A later version of
  the Clojure CLI may refuse them.

A file with another name (`deps-java21.edn`) is of no use to the Clojure CLI.

## Editors

An editor that starts its REPL through the Clojure CLI and finds `deps.edn` at the root of the
project it has open should need nothing else, and the `:nrepl` alias writes the `.nrepl-port`
file that editors look for when asked to connect to a running REPL. **None of this was tried
with an editor**: what was tried is the Clojure CLI itself, as above. Consult your editor's
documentation for how it chooses aliases (you will want `:test` for the tests).

## Java and Scala

First-party Java and Scala sources are not in the file. They have to be compiled before
Clojure can use them, which Pants does and a `deps.edn` cannot ask for. For a REPL that has
your compiled Java on its classpath, use `pants repl` (see [REPL usage](./repl-usage.md)).

## Regenerating

The file goes out of date when a `jvm_artifact` or a lockfile changes, when a source root is
added, when a `resources` target starts or stops being depended on, and when
`[coursier].repos`, `[nrepl].version` or `[rebel-repl].version` change. Generate it again (the
first line of the file has the command that wrote it):

```bash
pants generate-lockfiles --resolve=java21
pants generate-deps-edn --resolve=java21
```

## deps.edn or `pants repl`

| | `clj` with the generated `deps.edn` | `pants repl` |
|---|---|---|
| Third-party JARs | the declared artifacts at the lockfile's versions; the rest worked out by the Clojure CLI | exactly the lockfile's |
| First-party Java and Scala | not there | compiled, on the classpath |
| Source files | read from the workspace | read from the workspace |
| Needs regenerating | yes | no |

## Troubleshooting

### "deps.edn is there already, and was not generated by Pants"

See "A `deps.edn` that is there already" above.

### "There is no JVM resolve named ..."

The name given to `--resolve` is not one of `[jvm].resolves` in `pants.toml`. The message lists
those that are.

### "The lockfile ... of the resolve ... does not exist"

```bash
pants generate-lockfiles --resolve=java21
```

### "No source root found for ..."

`[source].root_patterns` in `pants.toml` leaves a Clojure file with no source root. See "Source
roots" in the README.

### A namespace cannot be found from the editor or `clj`

Look at `:paths` in the generated file: a namespace `my.app.core` has to be at
`my/app/core.clj` under one of them. If the directory you expect is missing, or `"."` is there
in its place, Pants' source roots are not what the code needs (it warns of this when the file
is generated). Generate the file again after changing them.

### A library is at another version than in Pants

The Clojure CLI worked out a transitive dependency differently from Pants' resolver. Declare
that library as a `jvm_artifact` of the resolve, generate the lockfile and the file again, and
it is a dependency of its own in both, at the version the lockfile then has. Two things to
know:

- Pants' resolver takes the newest version that anything asks for. For an older one, set
  `force_version=True` on the `jvm_artifact`.
- A library that is declared is resolved for its own sake, in Pants too. If another library
  had left out one of its dependencies, that dependency comes back, unless you leave it out
  with `exclusions` on the new `jvm_artifact`.

## See Also

- [Clojure deps.edn Reference](https://clojure.org/reference/deps_edn)
- [REPL usage](./repl-usage.md)
