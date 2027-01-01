# AOT Compilation in clojure_deploy_jar

`clojure_deploy_jar` makes an executable JAR with your code and all its dependencies. The main namespace
is compiled ahead of time (AOT), with all that it requires and with those you name in
[`aot_namespaces`](#compiling-more-than-main-requires). So none of that has to be
compiled when the application starts. The classes that macros generate (`defrecord`, core.async's `go`) are in the JAR too.

To leave out what is there already where the JAR runs, see
[Provided Dependencies](./provided_dependencies.md).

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

`pants package path/to:my-app` writes the JAR to `dist`, in a directory named after that of the target:

```bash
java -jar dist/path.to/my-app.jar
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

The manifest then has `com.example.MyApp` as its `Main-Class`.

The build sees the class as Clojure makes it, and does not read the source for it. So a `gen-class`
form counts wherever it is in the main namespace, also inside a `when` or made by a macro. If there
are several, the JAR starts with the first that has a `main` method.

## What Is Checked About the Main Namespace

After the main namespace has compiled, the build looks at the class that its `:gen-class` made. Each
of these stops the build, with a message that names the namespace and says what to change:

- **The namespace has no `:gen-class`.** Compiling it makes no class to start. A `:gen-class`
  in a comment or in a `(comment ...)` form does not count. A `(gen-class :name ...)` form does,
  in place of the `ns` clause.
- **The namespace does not define the main function**, and its class could do nothing but be
  started. The function is `-main`, or `<prefix>main` where the `:gen-class` sets a `:prefix`,
  and it is looked for in the main namespace, or in the `:impl-ns` where one is given.
  Started, such a JAR would only stop with `my.app.core/-main not defined`.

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

A `(gen-class ...)` form makes no `main` method unless it says `:main true`; the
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

Use it for a library that does not work when it is compiled ahead of time, or where the time to start
does not matter: all code is compiled each time the application starts.

A source-only JAR is put together in the same way as a compiled one, without the compile. What
`provided` leaves out and [what happens to files that several things ship](#when-several-things-ship-the-same-file)
are the same. The manifest has `Main-Class: clojure.main` and `X-Source-Only: true`.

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
`[clojure-package].timeout` is 600 seconds unless you change it, and `[clojure-package].jvm_options` is
where to give the compiler more memory.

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
  extension or with `.txt` or `.md`, are appended to one another unless the text is the same. With any other extension the first copy is kept, like any other file.

Classes for newer JVMs, under `META-INF/versions`, are kept, and the manifest is marked `Multi-Release`.

The licence and notice files of your dependencies are therefore all in the JAR, under the names that they
have. Some libraries have a file `META-INF/LICENSE` and others a directory `META-INF/license/`. Java has no
trouble with that, but where a file system takes the two for one name (macOS, Windows), the JAR cannot be
unpacked as a whole.

The compile uses the same order, so the copy of a namespace that gets compiled is the copy
that the JAR would load.

## Reproducible JARs

Building the same inputs twice gives JARs with the same files in them, but not the same bytes:
the entries carry the time of the build.

Set `[jvm].reproducible_jars`, as for Pants' own `deploy_jar`, and they all have one fixed time (1 January
2000, midnight):

```toml
[jvm]
reproducible_jars = true
```

Pants then also rewrites the JARs that it builds from `resources` and Java code, with a tool of its own, on
the JDK that `[jvm].tool_jdk` names. That has to be 17 or older, such as the default: on a newer one the
build can hang.

With or without the option, the entries are sorted after the manifest, and the class of a namespace is two
seconds later where it is the one to load. Clojure goes by these times: it loads the class if that is newer
than the source beside it, and otherwise compiles the source.

A source-only JAR is then the same byte for byte. A compiled one can still differ in the content of some
classes, also with the same JDK: Clojure's compiler does not always write the fields and methods of a
class in the same order, for example for a function that uses more than eight locals from around it. The
classes do the same all the same.

The build then runs with UTC as its time zone, whatever the machine's is and also if one of your JVM
options sets `-Duser.timezone`. Macros and other code that runs during the compile see UTC too.

## How It Works

1. Pants resolves the dependencies, with Coursier.
2. It starts one JVM with the application's classpath: your sources and all JARs, those of `provided`
   too. So the application is compiled with its own version of Clojure.
3. In that JVM, a script of the plugin (`scripts/pants_deploy_jar/`) compiles the main namespace, and then those
   of `aot_namespaces`. Clojure compiles what they require. The classes of provided namespaces are kept
   apart.
4. The same script writes the JAR: the classes, your sources and the JARs, without what is provided.

For a source-only JAR, step 3 is left out, and none of your code is loaded.

## Troubleshooting

### "No implementation of method" Errors

```
java.lang.IllegalArgumentException: No implementation of method: :foo of protocol:
#'some.lib/Protocol found for class: some.lib.SomeRecord
```

There are two copies of the protocol or of the record. A deploy JAR has one of each: see
[One copy of each class](./uberjar_comparison.md#one-copy-of-each-class). If you see this in one
all the same, try `main="clojure.main"`, which compiles nothing ahead, and report it.

### Verifying JAR Contents

```bash
jar tf dist/path.to/my-app.jar | grep '^my/app/'   # your namespace my.app and what is under it
```

### Debug Logging

What your code printed as it was loaded for the compile is in the debug log:

```bash
pants --level=debug package path/to:my-app
```

### A Build That Fails to Compile, or Never Finishes

When the compile fails, the message ends with the compiler's error. To look at the files of the
build, keep its sandbox:

```bash
pants --keep-sandboxes=on_failure package path/to:my-app
```

Compiling a namespace runs its top-level forms, and those of every namespace it requires. One
that never returns (it starts a server, or waits for input) would hold the build up for ever,
so a build is stopped after ten minutes. Move such a form into a function that `-main` calls.
For an application that is simply large, raise the limit:

```toml
[clojure-package]
timeout = 1800  # seconds; the default is 600
```

## References

- [Clojure - Ahead-of-time Compilation](https://clojure.org/reference/compilation)
- [Direct Linking in Clojure](https://clojure.org/reference/compilation#directlinking)
