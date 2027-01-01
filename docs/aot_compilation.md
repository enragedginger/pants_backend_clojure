# AOT Compilation in clojure_deploy_jar

This document explains how AOT (Ahead-of-Time) compilation works in the `clojure_deploy_jar` target.

## Overview

When you create a `clojure_deploy_jar`, the plugin delegates AOT compilation and uberjar packaging to **tools.build**, the official Clojure build tool. This provides reliable, battle-tested handling of all AOT compilation complexities.

The main namespace is AOT compiled along with all namespaces it transitively requires, and with those you name in [`aot_namespaces`](#compiling-more-than-main-requires), producing an executable JAR that starts quickly without runtime compilation.

## Basic Usage

```python
clojure_deploy_jar(
    name="my-app",
    main="my.app.core",
    dependencies=[":lib"],
)
```

The main namespace must include `(:gen-class)` and define a `-main` function:

```clojure
(ns my.app.core
  (:gen-class))

(defn -main [& args]
  (println "Hello, World!"))
```

### Running the JAR

```bash
java -jar my-app.jar
```

`pants run` packages the JAR if anything has changed, and then runs it that way with the JDK that
Pants manages, the one of the target's `jdk` field:

```bash
pants run path/to:my-app -- --port 8080
```

- What follows `--` is the application's arguments.
- The application runs in the build root, with your environment variables, and its exit code is
  that of `pants run`. The exceptions are `COURSIER_CACHE`, `COURSIER_ARCHIVE_CACHE` and
  `COURSIER_JVM_CACHE`: Pants sets these to find the JDK, and the application gets the same values.
  With `--no-pantsd`, it runs in the directory that you call Pants from.
- The JVM gets the options of `[jvm].global_options`, which cannot hold `-Xmx`. Pants sets no
  limit to its heap. To set one, or for options of a single run, use the variable that the JVM
  itself reads: `JAVA_TOOL_OPTIONS="-Xmx4g" pants run path/to:my-app`.
- With `restartable=True` on the target, `pants run` stops the application and starts it again
  when its code changes. A change that does not compile ends the run; with `pants --loop run`,
  Pants waits for the next change instead. Without `restartable` the application is left to run,
  and `pants --loop run` runs it again after it has ended.
- What the target leaves out of the JAR with `provided` is not there when it is run like this
  either. An application that needs it to start fails with a `ClassNotFoundException` or a
  `NoClassDefFoundError`, or for a Clojure namespace with "Could not locate".
- The JAR is built and run on your machine, whatever `environment` the target has.
- This is for `pants run` only. Another target cannot use the JAR as a tool, as the `runnable` of
  an `adhoc_tool` or in the `runnable_dependencies` of a `shell_command`.

## Using Custom Class Names with gen-class

You can specify a custom class name using `:gen-class :name`:

```clojure
(ns my.app.core
  (:gen-class :name com.example.MyApp))

(defn -main [& args]
  (println "Hello from custom class!"))
```

The manifest will use `com.example.MyApp` as the Main-Class, and this class will be correctly included in the uberjar.

**Use cases for custom class names:**
- Matching Java naming conventions (e.g., `com.company.ProductMain`)
- Integration with Java tools that expect specific class names
- Multi-main-class JARs where each entry point needs a distinct class name

The `:gen-class` is read from the source as Clojure reads it, so it can be laid out in any way,
with the options in any order and with metadata on the names.

## What Is Checked About the Main Namespace

After the main namespace has compiled, its `:gen-class` is read to find the class for the
manifest's `Main-Class`, and that class is checked. Each of these stops the build, with a
message that names the namespace and says what to change:

- **The namespace has no `:gen-class`.** Compiling it makes no class to start. A `:gen-class`
  in a comment or in a `(comment ...)` form does not count. A top-level `(gen-class :name ...)`
  form does, in place of the `ns` clause.
- **The namespace does not define the main function**, and its class could do nothing but be
  started. The function is `-main`, or `<prefix>main` where the `:gen-class` sets a `:prefix`,
  and it is looked for in the main namespace, or in the `:impl-ns` where one is given.
  Started, such a JAR would only stop with `my.app.core/-main not defined`.
- **The class cannot be found out.** A `gen-class` inside another form (a `when`, a macro
  call) cannot be read from the source; the build stops unless the class it made is the one a
  plain `(:gen-class)` would make. And the class that the `:gen-class` names has to be among
  the compiled classes.

A class that is used some other way than by being started has no `-main` and needs none: a
handler that a platform calls through an interface, for instance. So where the `:gen-class`
has `:implements`, `:extends` or `:methods`, a missing main function is a warning and the JAR
is built. Say so in the source and the warning goes too:

```clojure
(ns my.lambda.handler
  (:gen-class
    :name my.lambda.Handler
    :implements [com.amazonaws.services.lambda.runtime.RequestStreamHandler]
    :main false))
```

A top-level `(gen-class ...)` form makes no `main` method unless it says `:main true`; the
build warns when the class it would start the JAR with has none.

If the source does not compile, the build stops there with the compiler's own message, and
none of this is reached.

## Direct Linking

A deploy JAR is compiled **without** direct linking unless you ask for it:

```python
clojure_deploy_jar(
    name="my-app",
    main="my.app.core",
    dependencies=[":lib"],
    direct_linking=True,
)
```

With `direct_linking=True` the compile runs with Clojure's `:direct-linking true`. A compiled
call from one function to another becomes a static call, which is faster and makes smaller
classes.

**Trade-off**: giving a var a new function at run time (`with-redefs`, `alter-var-root`, an
instrumentation library) no longer changes what compiled callers call. Vars marked `^:redef`
or `^:dynamic` are the exception:

```clojure
(defn ^:redef my-configurable-fn []
  ...)
```

It applies to every namespace compiled into the JAR: your own, and those of libraries that
ship as source and are compiled along with them. A library that relies on redefining its vars
can therefore break, which is why the default is off, as it is in Clojure, tools.build and
Leiningen.

**With `provided`**: a direct-linked call names the class of the function it calls. If that
function is in a `provided` Clojure namespace, the class is not in the JAR, and the place the
JAR runs has to supply the namespace compiled, from the same source. Supplied as source, it
is loaded, but the JAR's compiled code does not find its classes and stops with
`NoClassDefFoundError`. Pants warns when a JAR is built with `direct_linking=True` and
`provided` Clojure code that was compiled from source. Without direct linking a provided
namespace can be supplied either way.

On a source-only JAR (`main="clojure.main"`) nothing is compiled, so the field has no effect,
and Pants warns if it is set.

## Source-Only Mode

To avoid AOT compilation entirely, use `clojure.main` as your main namespace:

```python
clojure_deploy_jar(
    name="my-app-source-only",
    main="clojure.main",
    dependencies=[":my-lib"],
)
```

Then run your app by specifying the namespace at runtime:
```bash
java -jar my-app-source-only.jar -m my.actual.namespace

# or
pants run path/to:my-app-source-only -- -m my.actual.namespace
```

**When to use source-only mode:**
- Libraries with known AOT compatibility issues
- Development/testing where startup time is acceptable
- Maximum compatibility with dynamically-loaded code

**Trade-offs:**
- Slower startup (10-30+ seconds for compilation at runtime)
- Must remember the `-m namespace` invocation

A source-only JAR is put together by the same tools.build step as a compiled one, without the
compile. So what several dependencies have a file for is merged in the same way: service
registrations under `META-INF/services`, `data_readers.clj`, notices and licence files. Classes
for newer JVMs under `META-INF/versions` are kept and the manifest is marked `Multi-Release`.
`provided` leaves things out by the same rule in both modes, and the order of precedence
described next is the same in both. The manifest has `Main-Class: clojure.main` and
`X-Source-Only: true`.

## Compiling More Than `main` Requires

A compiled JAR has classes for the main namespace and all that it requires. What the application
looks up as it runs (`requiring-resolve`, a system put together from configuration) works too, but
is compiled from source each time the application starts. `aot_namespaces` has it compiled ahead:

```python
clojure_deploy_jar(
    name="app",
    main="my-app.core",
    dependencies=[":lib", "src/my_app/handlers"],
    aot_namespaces=["my-app.handlers.**", "!my-app.handlers.dev", "some-library.jdbc"],
)
```

- `my-app.handlers` is that namespace alone, and `my-app.handlers.**` is `my-app.handlers` and every
  namespace under it. A pattern is about the namespaces of your `clojure_source` targets that the
  JAR contains. One of a library, or in a file of a `resources` target, has to be named in full.
- `!` takes out of what the other entries name, wherever it is in the list. A namespace that a
  compiled one requires is compiled all the same.
- The JAR has to contain the namespaces. Pants infers no dependency from this field, so put what
  `main` does not lead to in `dependencies`. The build stops when a namespace is not there, or when
  `provided` leaves it out.

The namespaces are loaded in order to compile them, after `main`. A large list takes time:
`[clojure-tools-build].timeout` is 600 seconds unless you change it, and
`[clojure-tools-build].compile_jvm_options` is where to give the compiler more memory.

## Manifest Attributes

`manifest` adds attributes to the JAR's manifest, compiled or source-only:

```python
clojure_deploy_jar(
    name="app",
    main="my-app.core",
    dependencies=[":lib"],
    manifest={"Add-Opens": "java.base/java.nio", "Implementation-Version": "1.4.2"},
)
```

Java goes by `Add-Opens`, `Add-Exports` and `Enable-Native-Access` in the JAR that it is started
with (`java -jar app.jar`), and ignores them in one that is on a classpath. `Main-Class` cannot be
set: it comes from the `:gen-class` of the main namespace.

## When Several Things Ship the Same File

A deploy JAR is one classpath root made out of many. When your code and a library, or two
libraries, have a file at the same path, one copy goes into the JAR. Which one is fixed, for
compiled and source-only JARs alike:

1. **Your Clojure sources and the classes compiled from them** come first.
2. **JARs built from your other targets** come next: `resources`, Java sources and the like.
3. **Third-party JARs** come last, in the order of the classpath.

So a first-party file always wins over a library's: your `logback.xml` or `config.edn` over one
a library ships, and a namespace of yours that deliberately shadows a library's over the
library's copy.

"The order of the classpath" is the order Pants gives the classpath when it runs the same code
under `test` or `check`, or under `repl` for that one target: breadth-first from the JAR's `dependencies`, a target's
dependencies in order of address, and a third-party artifact followed directly by its own
dependencies from the lockfile. It does not depend on what the JAR files are called, on how
many there are, or on the file system. If two libraries ship the same file and the wrong one
wins, the usual fix is to stop depending on one of them; the order is stable, not a tool for
choosing.

Under `test`, `check` and `repl` your Clojure sources also come first, but the JARs of step 2
are not moved ahead of third-party JARs there: they sit wherever the classpath order puts
them. A resource of yours that a library also ships is therefore certain to win in the deploy
JAR and not certain to win in a test.

Some files are not chosen between but merged, in the same order:

- Service registrations under `META-INF/services` are appended to one another.
- `data_readers.clj` and `data_readers.cljc` are merged into one map. If two declare the same
  tag, the first one's reader is kept, so yours beats a library's. (On a classpath of separate
  JARs, Clojure refuses to start when two files give a tag different readers; in a deploy JAR
  there is only the one merged file.)
- Lists of Log4j 2 plugins (`Log4j2Plugins.dat`) are merged, so that Log4j finds the layouts and
  appenders of every library. A plugin that two of them list is the first one's.
- `NOTICE`, `COPYRIGHT` and `LICENSE` files, at the root or under `META-INF`, named with no
  extension or with `.txt` or `.md`, are appended to one another unless the text is the same
  apart from case. With any other extension the first copy is kept, like any other file.

The licence and notice files of your dependencies are therefore all in the JAR. One case needs
a change of name. Some libraries have a file `META-INF/LICENSE` and others a directory
`META-INF/license/`, and a JAR is assembled by unpacking, which cannot hold both on a file
system that takes those for the same name (macOS, Windows). The directory's files go in as
they are; the text of the file goes in as `META-INF/LICENSE.txt`, appended to any file of that
name. The same is done where two libraries name the file differently only in the case of its
letters (`META-INF/LICENSE` and `META-INF/license`). It is done on every platform, so these
files come out the same wherever the JAR is built.

The compile uses the same order, so the copy of a namespace that gets compiled is the copy
that the JAR would load.

## Reproducible JARs

Building the same inputs twice gives JARs with the same files in them, but not the same bytes:
the entries for your own files, for directories and for the manifest carry the time of the
build, and the entries are in the order the file system lists them.

Set `[jvm].reproducible_jars`, as for Pants' own `deploy_jar`, and the JAR is written once more:

```toml
[jvm]
reproducible_jars = true
```

Pants does this with a tool of its own, on the JDK that `[jvm].tool_jdk` names. That has to be 17 or
older, such as the default: on a newer one the build can hang.

Two builds of the same inputs then have the same entries in the same order, with the same times. After
the manifest, the entries are sorted, and they have one fixed time (1 January 2000, midnight). Only the class of a
namespace is two seconds later where it is the one to load. Clojure goes by these times: it loads the
class if that is newer than the source beside it, and otherwise compiles the source. The extra pass
over the JAR takes a little time, and Pants leaves the option off by default.

A source-only JAR is then the same byte for byte. A compiled one can still differ in the content of some
classes, also with the same JDK: Clojure's compiler does not always write the fields and methods of a
class in the same order, for example for a function that uses more than eight locals from around it. The
classes do the same all the same.

The build then runs with UTC as its time zone, whatever the machine's is and also if one of your JVM
options sets `-Duser.timezone`. Macros and other code that runs during the compile see UTC too.

## How It Works

### tools.build Integration

The plugin uses Clojure's official **tools.build** library to handle AOT compilation and uberjar creation. This approach:

1. **Delegates complexity**: tools.build handles all the intricacies of AOT compilation
2. **Uses Pants-resolved classpaths**: Dependencies are resolved by Pants/Coursier, not tools.deps
3. **Maintains classpath isolation**: tools.build runs in its own JVM, separate from application compilation

### The Process

1. **Pants resolves dependencies** using Coursier
2. **tools.build compiles** your main namespace, and those of `aot_namespaces` (Clojure transitively compiles required namespaces)
3. **tools.build packages** the uberjar with compiled classes and dependency JARs

```
┌─────────────────────────────────────────────────────────────────────┐
│                     JVM Process (started by Pants)                  │
│  Classpath: tools.build + Clojure + tools.deps + tools.namespace   │
│                                                                     │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │  The build script (`scripts/deploy_jar/` in the plugin)      │   │
│  │                                                              │   │
│  │  (b/compile-clj {:basis compile-basis ...})                  │   │
│  │        │                                                     │   │
│  │        ▼  forks new JVM                                      │   │
│  │  ┌──────────────────────────────────────────────────────┐   │   │
│  │  │  Compilation subprocess                               │   │   │
│  │  │  Classpath: src/ + compile-libs/*.jar                 │   │   │
│  │  │  (includes provided deps for type resolution)         │   │   │
│  │  └──────────────────────────────────────────────────────┘   │   │
│  │                                                              │   │
│  │  (b/uber {:basis uber-basis ...})                            │   │
│  │        │                                                     │   │
│  │        ▼  reads the JARs Pants named, in Pants' order        │   │
│  │  ┌──────────────────────────────────────────────────────┐   │   │
│  │  │  Packages: classes/ + uber-libs/*.jar → app.jar       │   │   │
│  │  │  (excludes provided deps from final JAR)              │   │   │
│  │  └──────────────────────────────────────────────────────┘   │   │
│  └─────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────┘
```

### Classpath Isolation

tools.build maintains strict classpath isolation:

- **tools.build classpath**: Contains tools.build, Clojure, tools.deps, etc.
- **Compile classpath**: Your sources + ALL dependencies (including provided)
- **Uber classpath**: Your sources + runtime dependencies (excluding provided)

When `b/compile-clj` runs, it forks a NEW JVM with only the application's classpath. This ensures your application is compiled with its own Clojure version, not the tools.build's version.

## Macro-Generated Classes

tools.build correctly handles macro-generated classes. When macros like `defrecord`, `deftype`, or library-specific macros (Specter's `declarepath`, core.async's `go`) generate classes, they are properly included in the final JAR.

### Libraries with this pattern

- **Specter** - `declarepath`, `providepath` macros
- **core.async** - `go` macro generates state machine classes
- **core.match** - pattern compilation generates internal classes

## Troubleshooting

### "No implementation of method" Errors

If you see errors like:
```
java.lang.IllegalArgumentException: No implementation of method: :foo of protocol:
#'some.lib/Protocol found for class: some.lib.SomeRecord
```

This typically indicates a protocol/class identity mismatch. The tools.build integration should handle most cases correctly. If you still see this error:

1. Ensure you're using the latest version of pants-backend-clojure
2. Check if the library has any special packaging requirements
3. Try using source-only mode: `main="clojure.main"`
4. Try marking the problematic library as `provided` if it should be supplied at runtime

### Verifying JAR Contents

To inspect what classes are in your JAR:

```bash
# List all classes
jar tf dist/my-app.jar | grep '\.class$'

# Check for first-party classes
jar tf dist/my-app.jar | grep '^myapp/'

# Check for third-party classes
jar tf dist/my-app.jar | grep '^clojure/core'
```

### Debug Logging

To see packaging details, run Pants with debug logging:

```bash
pants --level=debug package //path/to:my_deploy_jar
```

The output of the tools.build process is then logged: what was compiled, how many JARs went in,
which class files of provided namespaces were left out, and the `Main-Class`.

### A Build That Fails to Compile, or Never Finishes

When the compile fails, the message ends with the compiler's error and a line such as
`working dir preserved: __tmp/compile-clj1234`. That directory is inside the sandbox Pants ran
the build in, which is removed afterwards. To look at it, keep the sandbox:

```bash
pants --keep-sandboxes=on_failure package //path/to:my_deploy_jar
```

Compiling a namespace runs its top-level forms, and those of every namespace it requires. One
that never returns (it starts a server, or waits for input) would hold the build up for ever,
so a build is stopped after ten minutes. Move such a form into a function that `-main` calls.
For an application that is simply large, raise the limit:

```toml
[clojure-tools-build]
timeout = 1800  # seconds; the default is 600
```

## Provided Dependencies

When using `provided` dependencies (dependencies available at runtime but not bundled in the JAR):

1. AOT-compiled classes for provided namespaces are excluded from the JAR. That covers your own
   provided namespaces and the namespaces of provided libraries that ship source, which are
   compiled along with your code
2. Provided library JARs are not extracted into the uberjar

See [Provided Dependencies](./provided_dependencies.md) for more information.

## Migration Guide

### From Old API (with `aot` field)

If you were using the old `aot` field, here's how to migrate:

| Old Mode | New Equivalent | Notes |
|----------|----------------|-------|
| `aot=()` (default) | Just specify `main` | Unchanged behavior |
| `aot=[":none"]` | `main="clojure.main"` | Run with `java -jar app.jar -m namespace` |
| `aot=[":all"]` | Just specify `main` | Compiles what `main` requires. For more, `aot_namespaces=["my-app.**"]` |
| `aot=["ns1", "ns2"]` | `aot_namespaces=["ns1", "ns2"]` | Only needed for namespaces that `main` does not require |

## References

- [Clojure - Ahead-of-time Compilation](https://clojure.org/reference/compilation)
- [Direct Linking in Clojure](https://clojure.org/reference/compilation#directlinking)
- [tools.build documentation](https://clojure.org/guides/tools_build)
