# Provided Dependencies in Clojure Deploy JARs

Provided dependencies are needed to compile your code, but are left out of the JAR, because they are
there already where it runs: the servlet API in Tomcat or Jetty, the libraries of a platform such as
AWS Lambda or Apache Spark, an interface that another component brings. Name them in the `provided`
field of a `clojure_deploy_jar`. It plays the part of Maven's
[`provided` scope](https://maven.apache.org/guides/introduction/introduction-to-dependency-mechanism.html#dependency-scope).

```python
clojure_deploy_jar(
    name="app",
    main="myapp.core",
    dependencies=[":lib"],
    provided=["//3rdparty/jvm:servlet-api"],
)
```

Do not name what the place does not supply. The application then fails with a
`ClassNotFoundException` or a `NoClassDefFoundError`.

## What is left out

The JAR holds everything that can be reached from the `clojure_deploy_jar` **without passing through
a provided target**. The provided targets themselves, and whatever can be reached only through
them, are left out.

This holds for your Clojure sources, your Java sources, `resources` and `jvm_artifact` targets, and
for the dependencies that exist only in the lockfile.

Three examples show what it means.

**A provided target does not take with it what the rest of the application uses.** Every Clojure
target depends on the Clojure runtime, the provided one included. The application depends on
Clojure too, so Clojure stays in the JAR:

```python
clojure_deploy_jar(
    name="app",
    main="myapp.core",
    dependencies=[":core"],   # core requires platform.api and other namespaces
    provided=[":api"],        # platform.api is supplied where the JAR runs
)
# In the JAR: myapp.core, everything else it requires, Clojure.
# Left out:   platform.api, and anything that only platform.api uses.
```

**An artifact named in `provided` is left out even if a library you keep depends on it.** Naming it
settles the matter, as an explicit `provided` scope does in Maven. Its own dependencies go with it,
unless something you keep reaches them some other way:

```python
clojure_deploy_jar(
    name="app",
    main="myapp.core",
    dependencies=[":core", ":http-library"],   # http-library depends on servlet-api
    provided=[":servlet-api"],
)
# In the JAR: myapp.core, http-library and its other dependencies.
# Left out:   servlet-api, and what only servlet-api depends on.
```

**Clojure itself can be provided**, for a JAR that is loaded into a JVM that already has Clojure.
Every target depends on it, and it is still left out, because it was named:

```python
clojure_deploy_jar(
    name="plugin",
    main="myplugin.core",
    dependencies=[":core"],
    provided=["//3rdparty/jvm:clojure"],
)
# Left out: clojure, spec.alpha and core.specs.alpha, unless a library you keep needs one of
# the last two itself.
```

A large library such as Apache Spark or Rama can be provided the same way: its many dependencies in
the lockfile are left out with it, except the ones a library you keep reaches without passing through
a provided artifact.

To leave out a dependency that something you keep needs too, name it in `provided` as well.

## Where a provided target has to appear

`provided` leaves out things the JAR would otherwise contain, so a provided target has to be
something the deploy JAR depends on: listed in `dependencies`, or reached through the targets
listed there (a namespace your code requires, an artifact another artifact depends on). It also has
to be there for the code to compile against it. If your code imports a servlet class, for example,
Pants finds the dependency on `servlet-api` by itself.

If a target named in `provided` is none of those, it has no effect, and Pants warns:

```
[WARN] The `provided` field of src/myapp:app names src/other:thing, which the jar would not contain anyway ...
```

A target generator in `provided` (a `clojure_sources`) stands for every file it generates, and a
generic `target(...)` stands for the targets it groups.

## Provided targets that are not Clojure

A provided Java target or `resources` target is left out in the same way and by the same rule.
Pants puts such a target on the classpath as a JAR of its own (the compiled classes of a
`java_sources`, the files of a `resources`), and it is that JAR which is left out:

```python
java_sources(name="platform-api")          # src/platform/Api.java, supplied where the JAR runs

clojure_deploy_jar(
    name="app",
    main="myapp.core",
    dependencies=[":core"],                # core imports platform.Api
    provided=["src/platform:platform-api"],
)
# In the JAR: myapp.core and what else it uses.
# Left out:   platform/Api.class.
```

Your code is still compiled against a provided target, so it has to be supplied where the JAR
runs, exactly as a provided library has to be.

A `resources` target can hold Clojure source. If it is provided and your code requires a
namespace from it, the classes compiled from that namespace are left out with the file.

One file of a `java_sources` or `resources` target can be provided by its own address
(`src/platform/Api.java`), also when your code depends on the target by its name: the other
files stay.

Java files that depend on each other are compiled together, into one JAR. If some of them are
provided and others are kept, that JAR cannot be split: it stays in the deploy JAR whole, and
Pants warns and names the targets. Provide all of them (naming the `java_sources` target
does, when they are all files of that one target), or break the cycle.

## Which JAR an artifact is

A provided `jvm_artifact` is found in the lockfile by its **groupId:artifactId**, at whatever
version the lockfile pins, and the JAR left out is exactly that entry's. An artifact whose name
only begins the same way is another artifact: providing `org.example:lib` leaves
`org.example:lib_2.13` alone.

## Lockfiles from older Coursier versions

Coursier 2.1.24 and older, which Pants 2.33 and 2.34 use unless told otherwise, can write a lockfile in
which some dependency links are missing. Deciding what to leave out from such a lockfile errs towards
keeping. A JAR is left out only if it is a provided artifact or under one. From each library you
keep, the direct links are followed, never through a provided artifact; and where the lockfile's
full list of a kept library's dependencies holds no provided artifact at all, that whole list is
kept as well. When `provided` is used with such a lockfile, Pants warns and names it; regenerating
it with a newer Coursier is the fix: see [Known Issues](../README.md#coursier-drops-transitive-dependencies)
in the README.

The same warning appears for a lockfile that is correct, where a library's POM excludes a
dependency of one of its own dependencies (`<exclusions>`). Regenerating changes nothing then,
and the warning can be ignored or silenced with `[GLOBAL].ignore_warnings`.

## Compiled classes of provided code

Your code is compiled with everything on the classpath, provided or not. That compiles the provided
Clojure namespaces too: your own, and those of libraries that ship source, as most do. Their classes
are left out of the JAR, whatever they are called and however they are made (`defrecord`,
`:gen-class :name`, `gen-interface`). Providing `a.b` does not touch `a.b-client` or `a.b.impl`.

The exception is a namespace that something you keep has too, because another JAR bundles a copy or
because you have your own file for it. Your application has that namespace whether or not the
provided library is there, so its classes stay.

Be careful with a library that is supplied as source where your JAR runs. Compiled code can refer to
a library's classes by name: a `defrecord` that implements one of its protocols inline, an
`instance?` check, a type hint, an `:import` of one of its records. Those classes exist only once the
library has been loaded, and compiled code that names them fails with `NoClassDefFoundError` if they
are not on the classpath as class files. Either have the library supplied compiled (as Clojure itself
is), or do not provide it. With [direct linking](./aot_compilation.md#direct-linking), this goes for
every provided namespace.

## Complete example: a servlet

A servlet, for the `WEB-INF/lib` of a web application on Tomcat 9. Tomcat has the servlet API. Compojure
goes into the JAR.

```
pants.toml                 # as under "Installation" in the README
3rdparty/jvm/BUILD
src/myapp/BUILD
src/myapp/servlet.clj
```

`3rdparty/jvm/BUILD`:

```python
jvm_artifact(
    name="clojure",
    group="org.clojure",
    artifact="clojure",
    version="1.12.0",
)

jvm_artifact(
    name="compojure",
    group="compojure",
    artifact="compojure",
    version="1.7.0",
)

# Tomcat has this.
jvm_artifact(
    name="servlet-api",
    group="javax.servlet",
    artifact="javax.servlet-api",
    version="4.0.1",
)
```

`src/myapp/BUILD`:

```python
clojure_sources(name="lib")

clojure_deploy_jar(
    name="app",
    main="myapp.servlet",
    dependencies=[":lib"],
    provided=["//3rdparty/jvm:servlet-api"],
)
```

`src/myapp/servlet.clj`:

```clojure
(ns myapp.servlet
  (:require [compojure.core :refer [GET routes]]
            [compojure.route :as route])
  (:import (javax.servlet.http HttpServletRequest HttpServletResponse))
  (:gen-class
   :name myapp.Servlet
   :extends javax.servlet.http.HttpServlet
   :main false))

(def app
  (routes
   (GET "/hello/:name" [name] (str "Hello, " name))
   (route/not-found "Not found")))

(defn -doGet [_this ^HttpServletRequest request ^HttpServletResponse response]
  (let [{:keys [status body]} (app {:request-method :get, :uri (.getRequestURI request)})]
    (.setStatus response (int status))
    (.write (.getWriter response) (str body))))
```

Pants finds the dependencies on Compojure and the servlet API from the `ns` form. Generate the
lockfile and build the JAR:

```bash
pants generate-lockfiles
pants package src/myapp:app
```

The JAR is `dist/src.myapp/app.jar`. It has your classes, Compojure and all that Compojure needs,
Clojure included, and not the servlet API. This prints nothing:

```bash
unzip -l dist/src.myapp/app.jar | grep javax/servlet
```

With the Coursier that Pants 2.33 and 2.34 use by default, there is a warning about the lockfile: see
[above](#lockfiles-from-older-coursier-versions). The JAR is right all the same.

## If something is wrong

- **A class is missing when the JAR runs.** Check that the place supplies the library, in a version
  that fits. `pants run` of the target runs the JAR as it is, so provided classes are missing there
  too. If they are needed to start the application, run it where they are supplied, or give it a
  second `clojure_deploy_jar` without `provided` to run on your machine.
- **The JAR has a dependency of something that you provided.** Something that you keep needs it too:
  see [What is left out](#what-is-left-out). `pants dependencies --transitive src/myapp:app` lists
  the targets that the JAR depends on.
- **The build does not find a provided class.** Nothing that the deploy JAR depends on leads to the
  provided target. Add it to `dependencies`.
