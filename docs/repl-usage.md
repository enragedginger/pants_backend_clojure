# Clojure REPL Usage Guide

## Starting a REPL

`pants repl` has to be told which REPL to start, and given a target:

```bash
pants repl --shell=clojure projects/example/project-a/src:java17
```

- **The shell.** Pants' own default for `[repl].shell` is `python`. `pants repl path/to:target`
  with no `--shell` therefore ends with `'python' is not a registered REPL` (or starts a Python
  REPL, in a repository that has the Python backend). Pass `--shell=clojure`, `--shell=nrepl` or
  `--shell=rebel`, or set it once in `pants.toml`:

  ```toml
  [repl]
  shell = "nrepl"
  ```

- **The target.** The REPL's classpath is that of the targets it is given. With no target there
  is no Clojure on it, and the JVM ends with `Could not find or load main class clojure.main`.

### Target Address Format

The example targets of this repository are named after their resolve:
- Directory target: `projects/example/project-a/src:java17`
- File target: `projects/example/project-a/src/example/project_a/core.clj:../../java17`

Use `pants list <directory>::` to see available targets.

## REPL Variants

### Standard Clojure REPL

```bash
pants repl --shell=clojure projects/example/project-a/src:java17
```

- The `clojure.main` REPL, in the terminal
- Reads source files from the workspace, so an edited file is picked up by `(require ... :reload)`

### nREPL Server (for IDE integration)

```bash
pants repl --shell=nrepl projects/example/project-a/src:java17
```

- Starts an nREPL server on a free port that the OS picks (the default, `[nrepl].port = 0`)
- For editor integration (Calva, CIDER, Cursive, etc.)
- For a fixed port: `--nrepl-port=<port>`, or `port` under `[nrepl]` in `pants.toml`
- Writes the port to `.nrepl-port` in the build root, where editors look for a running
  server, and removes the file when the server ends (Ctrl-C). Keep `.nrepl-port` out of
  version control. A server that is killed outright leaves the file behind. Two servers in
  one build root share the one `.nrepl-port`: the later one writes its port over the
  other's, and whichever ends first removes the file while the other still runs.
- Prints one line when it is ready:
  `nREPL server started on port 54321 on host localhost - nrepl://localhost:54321`
  (the port differs from run to run unless one is set)
- The server is started by nREPL's own command line (`nrepl.cmdline`), so nREPL's config
  files are read as they are outside Pants: `.nrepl.edn` in the build root and
  `~/.nrepl/nrepl.edn` (or `nrepl.edn` in the directory that `NREPL_CONFIG_DIR` names). The
  host and port that Pants passes take precedence over theirs. Middleware that a config file
  names is loaded, so it has to be on the REPL's classpath: with `cider.nrepl/cider-middleware`
  in `~/.nrepl/nrepl.edn`, the server does not start unless `cider-nrepl` is in
  `[nrepl].extra_artifacts` (or a dependency in the resolve). Point `NREPL_CONFIG_DIR` at
  another directory to leave that config out.

#### Editor middleware (CIDER and others)

Editors add features to nREPL with middleware, which comes in artifacts of its own: CIDER
(and Calva, Conjure and vim-fireplace) can use `cider-nrepl`. Two `[nrepl]` options put
them in the server without making them dependencies of your code:

- `extra_artifacts`: Maven coordinates (`group:artifact:version`) of more JARs for the
  server's classpath.
- `middleware`: the middleware vars to start the server with. They are passed to nREPL as one
  `--middleware` option.

```bash
pants repl --shell=nrepl projects/example/project-a/src:java17 \
  --nrepl-extra-artifacts=cider:cider-nrepl:0.64.1 \
  --nrepl-middleware=cider.nrepl/cider-middleware
```

- The extra artifacts are fetched without a lockfile, as nREPL itself is, and are part of no
  resolve: they don't change what your code depends on, or `pants test` and `pants package`.
- They are resolved together with nREPL, so they bring one nREPL: the highest version of
  `[nrepl].version` and of those the extra artifacts depend on. (cider-nrepl 0.64.1 depends on
  nREPL 1.7.0, so with the default `[nrepl].version` the server runs 1.7.0.) If your code itself
  depends on nREPL, the server runs the version in your resolve instead, because the JARs of
  your code come first on the classpath.
- Which middleware, and which version of it, is each developer's choice, so set these where
  each developer chooses: in the command an editor runs to start the server, on the command
  line, or in `~/.pants.rc`. Set them in `pants.toml` only for what everyone working in the
  repository wants. On the command line, `--nrepl-extra-artifacts=x` (without `[...]`) adds
  to what the config files say.
- nREPL takes the last `--middleware` it is given, so one given after `--` replaces
  `[nrepl].middleware`. A `--middleware` on the command line also replaces the `:middleware`
  of nREPL's config files, unless one of the two is marked `^:concat` (nREPL 1.7.0 and
  later).

**nREPL runs any code it is sent, and does not ask who is sending it.** It binds to
`127.0.0.1` by default, so only programs on your own machine can reach it. With
`--nrepl-host` set to anything else (`0.0.0.0`, the machine's address), everyone who can
reach that address on the network can run code as you. The same goes for `--bind` given
after `--`. (A `:bind` in an nREPL config file changes nothing: Pants always passes its own.)

### Rebel Readline REPL (Enhanced)

```bash
pants repl --shell=rebel projects/example/project-a/src:java17
```

- Syntax highlighting, multi-line editing, completion
- Needs a real terminal
- Keeps its history in `.rebel_readline_history`, in the build root: keep that out of version
  control too
- Some of its JARs are only on Clojars, so `https://repo.clojars.org/` has to be among
  `[coursier].repos`

## What a REPL Can Load

The classpath of a REPL is, in this order:

1. **The source roots** of the Clojure files it loads, as directories of the workspace. These
   are Pants' source roots (see "Source roots" in the README). They are read as they are on
   disk, which is what makes an edit visible to the running REPL.
2. **The JARs** those targets depend on, as they were when the REPL started: third-party
   libraries from the lockfile, first-party Java compiled by Pants, and resources. A change to
   any of these needs a new REPL.
3. The JARs of nREPL (and `[nrepl].extra_artifacts`) or Rebel Readline, for those shells. They come
   last, so a library that the code and the shell both have is the code's. Rebel Readline brings the
   Clojure it was built with, 1.8.0, and the REPL runs the Clojure of your resolve all the same.

Which targets are loaded depends on `[clojure-repl].load_resolve_sources`:

- **On (the default):** the targets given, and every other `clojure_source` and `clojure_test`
  target of the same resolve, with all that they depend on. Any namespace of the resolve can
  be required, whether or not a BUILD file says the given target depends on it.

  ```clojure
  user=> (require '[example.project-a.core :as a])
  nil
  user=> (require '[example.project-b.core :as b])
  nil
  user=> (b/use-project-a)
  "Project B using: example common value"
  ```

- **Off (`--no-clojure-repl-load-resolve-sources`):** the targets given and what they depend
  on, and nothing else. It starts faster in a large repository.

  ```bash
  pants repl --shell=clojure --no-clojure-repl-load-resolve-sources projects/example/project-a/src:java17
  ```

  ```clojure
  user=> (require '[example.project-c.core :as c])
  Execution error (FileNotFoundException) at user/eval1 (REPL:1).
  Could not locate example/project_c/core__init.class...
  ```

**Neither mode keeps files apart.** A source root is a directory, and a directory on the
classpath shows everything under it: the files of targets that were not asked for, of other
resolves, and of no target at all, test files beside sources, and data files that no
`resources` target declares. Where the root of the repository is itself a source root, that
is the whole repository. What turning `load_resolve_sources` off limits is which source roots
and which JARs are there. In the example above `project-c` cannot be loaded because it has a
source root of its own, which is not on the classpath; a namespace that shares a source root
with a loaded target can be found, and then fails only if a library it needs is missing.

So a namespace that loads in a REPL may still be one that a BUILD file does not declare a
dependency on. `pants check` and `pants test` run in a sandbox with declared and inferred
dependencies only, and are what tells you. The same goes for a library that is there only
because the shell brought it: under `--shell=rebel`, `clojure.data.json`, `clojure.tools.reader`
and ClojureScript can be required, whether or not your code depends on them.

The directories come before the JARs: a file in the workspace wins over one of the same path
in a JAR.

## The JDK

A resolve is a set of third-party dependencies with a lockfile. It is not a JDK, and a
resolve named `java17` runs on whatever JDK its targets ask for. The JDK is chosen by:

- the `jdk` field of a target, for example `clojure_sources(jdk="temurin:17")`;
- or else `[jvm].jdk` in `pants.toml`.

A REPL takes it from the targets it was given on the command line, and not from the others
that `load_resolve_sources` adds. If the given targets name different JDKs, the newest is used.

In this repository `projects/example/project-a/src:java17` sets no `jdk`, and `[jvm].jdk` is
`temurin:11`:

```clojure
user=> (System/getProperty "java.specification.version")
"11"
```

## Configuration Options

### Clojure REPL

```bash
# View all options
pants help clojure-repl
pants help-advanced clojure-repl  # jvm_options is listed here
```

- `--[no-]clojure-repl-load-resolve-sources`: Load all sources in resolve (default: True)
- `--clojure-repl-jvm-options="['-Xmx4g', '-Djdk.attach.allowAttachSelf']"`: JVM options for
  the REPL, of whichever shell. They come after those of `[jvm].global_options`, which a
  REPL gets like every other JVM that Pants starts. Pants sets no heap size for a REPL, so
  `-Xmx` belongs here.

### Arguments after `--`

`pants repl --shell=<shell> <targets> -- <args>` puts `<args>` at the end of the REPL's command line:

- `clojure` and `rebel`: they are the session's `*command-line-args*`. They are not options
  of `clojure.main`: `-i` and `-e` cannot be given this way.
- `nrepl`: they are more options for nREPL's command line, such as `--middleware "[my.ns/wrap]"`.
  They come after the ones Pants gives, and the last of two holds: `-- --port 7999` is the port.

### nREPL

```bash
# View all options
pants help nrepl
```

- `--nrepl-port=<port>`: Port to bind to (default: 0, a free port that the OS picks)
- `--nrepl-host=<host>`: Host to bind to (default: 127.0.0.1)
- `--nrepl-version=<version>`: nREPL version (default: 1.4.0)
- `--nrepl-extra-artifacts=<group:artifact:version>`: More JARs for the server, such as an
  editor's middleware (see "Editor middleware" above)
- `--nrepl-middleware=<ns/var>`: Middleware to start the server with

### Rebel Readline

```bash
# View all options
pants help-advanced rebel-repl
```

- `--rebel-repl-jvm-options=<options>`: JVM options for this shell only, after those of
  `[clojure-repl].jvm_options`
- `--rebel-repl-version=<version>`: Rebel Readline version (default: 0.1.4). The plugin comes
  with a lockfile for the default version, which names each of Rebel Readline's JARs with its
  checksum. Another version needs a lockfile of its own, generated once and committed:

  ```toml
  [rebel-repl]
  version = "0.1.5"
  lockfile = "locks/rebel-repl.lock"
  ```

  ```bash
  pants generate-lockfiles --resolve=rebel-repl
  ```

  With `version` set to anything but the default and no `lockfile`, the REPL does not start,
  and says this.

## Troubleshooting

### "'python' is not a registered REPL"

**Cause**: No `--shell` was given, and Pants' default shell is `python`. (In a repository
with the Python backend, a Python REPL starts instead.)

**Solution**: Add `--shell=clojure` (or `nrepl`/`rebel`), or set `[repl].shell` in `pants.toml`.

```bash
pants repl --shell=clojure projects/example/project-a/src:java17
```

### "Could not find or load main class clojure.main"

**Cause**: There is no Clojure on the REPL's classpath. Either no target was given, or
nothing the given targets depend on brings `org.clojure:clojure` with it.

**Solution**: Give a target, and see that it depends on a `jvm_artifact` for Clojure:

```bash
pants repl --shell=clojure projects/example/project-a/src:java17
pants dependencies --transitive projects/example/project-a/src:java17
```

### "Could not locate ... on classpath" for a namespace whose file is there

**Cause**: The file is not where its namespace says, counted from a source root that Pants
knows of. Pants warns of this ("a namespace that cannot be loaded from the source root Pants
has for the file") when it works out the dependencies of Clojure code, once after each
change; `generate-deps-edn` alone does not get that far.

**Solution**: Tell Pants its source roots: see "Source roots" in the README. `pants roots`
lists the ones it has found.

### "Address already in use" (nREPL)

**Cause**: A fixed port was set (`--nrepl-port` or `[nrepl].port`) and it is already in use.
The default, 0, cannot collide.

**Solution**: Specify a different port, or 0 to have nREPL take a free one (it prints the
port and writes it to `.nrepl-port`):

```bash
pants repl --shell=nrepl --nrepl-port=7889 projects/example/project-a/src:java17
pants repl --shell=nrepl --nrepl-port=0 projects/example/project-a/src:java17
```

## Working with Multiple Resolves

If your project uses multiple JVM resolves, give a target of the one you want. In this
repository each example directory has a target for each of two resolves:

```bash
pants repl --shell=clojure projects/example/project-a/src:java17
pants repl --shell=clojure projects/example/project-a/src:java21
```

The REPL loads the Clojure targets of that resolve and its third-party libraries, and not
those of the other. (Files are another matter: see "What a REPL Can Load". And the JDK is
not the resolve's to choose: see "The JDK".) Targets of two resolves cannot be given at once.

## See Also

- [generate-deps-edn Goal](./generate-deps-edn.md) - Generate deps.edn for IDE integration
