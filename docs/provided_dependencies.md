# Provided Dependencies in Clojure Deploy JARs

## Overview

Provided dependencies (the counterpart of Maven's "provided" scope) are dependencies that are needed during compilation but should be excluded from the final JAR file. This is useful when deploying applications to environments that already provide certain libraries.

## When to Use Provided Dependencies

Use provided dependencies when:

1. **Servlet Containers**: Deploying to Tomcat, Jetty, or other servlet containers that provide `javax.servlet` APIs
2. **Platform Libraries**: Deploying to platforms that provide their own versions of common libraries (e.g., AWS Lambda, Google Cloud Functions)
3. **Interface Dependencies**: You're building against an API/interface that will be provided at runtime by a different component
4. **Avoiding Version Conflicts**: The runtime environment provides a specific version of a library that must be used

## Maven Comparison

For users familiar with Maven, the `provided` field plays the part of Maven's "provided" scope. What is left out
of the JAR follows the same idea as Maven's, stated under [What is left out](#what-is-left-out) below:

**Maven**:
```xml
<dependency>
    <groupId>javax.servlet</groupId>
    <artifactId>javax.servlet-api</artifactId>
    <version>4.0.1</version>
    <scope>provided</scope>
</dependency>
```

**Pants**:
```python
jvm_artifact(
    name="servlet-api",
    group="javax.servlet",
    artifact="javax.servlet-api",
    version="4.0.1",
)

clojure_deploy_jar(
    name="app",
    main="my.app.core",
    dependencies=[..., "//3rdparty/jvm:servlet-api"],
    provided=["//3rdparty/jvm:servlet-api"],
)
```

## How It Works

### What is left out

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
    provided=["3rdparty/jvm:clojure"],
)
# Left out: clojure, spec.alpha and core.specs.alpha, unless a library you keep needs one of
# the last two itself.
```

A large library such as Apache Spark or Rama can be provided the same way: its many dependencies in
the lockfile are left out with it, except the ones a library you keep reaches without passing through
a provided artifact.

### Where a provided target has to appear

`provided` leaves out things the JAR would otherwise contain, so a provided target has to be
something the deploy JAR depends on: listed in `dependencies`, or reached through the targets
listed there (a namespace your code requires, an artifact another artifact depends on). It also has
to be there for the code to compile against it.

If a target named in `provided` is none of those, it has no effect, and Pants warns:

```
[WARN] The `provided` field of src/myapp:app names src/other:thing, which the jar would not contain anyway ...
```

A target generator in `provided` (a `clojure_sources`) stands for every file it generates, and a
generic `target(...)` stands for the targets it groups.

### Provided targets that are not Clojure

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

### Which JAR an artifact is

A provided `jvm_artifact` is found in the lockfile by its **groupId:artifactId**, at whatever
version the lockfile pins, and the JAR left out is exactly that entry's. An artifact whose name
only begins the same way is another artifact: providing `org.example:lib` leaves
`org.example:lib_2.13` alone.

### Lockfiles from older Coursier versions

Coursier 2.1.24 and older, which Pants 2.33 uses unless told otherwise, can write a lockfile in which
some dependency links are missing. Deciding what to leave out from such a lockfile errs towards
keeping. A JAR is left out only if it is a provided artifact or under one. From each library you
keep, the direct links are followed, never through a provided artifact; and where the lockfile's
full list of a kept library's dependencies holds no provided artifact at all, that whole list is
kept as well. When `provided` is used with such a lockfile, Pants warns and names it; regenerating
it with a newer Coursier, pinned as the README's Known Issues shows, is the fix.

The same warning appears for a lockfile that is correct, where a library's POM excludes a
dependency of one of its own dependencies (`<exclusions>`). Regenerating changes nothing then,
and the warning can be ignored or silenced with `[GLOBAL].ignore_warnings`.

### AOT Compilation

Provided dependencies are **available during AOT compilation**. The Pants backend ensures that:

1. AOT compilation has access to all dependencies (including provided ones)
2. The final JAR excludes provided dependencies
3. Both source files and compiled `.class` files from provided dependencies are excluded

Which compiled classes belong to a provided namespace is worked out after compilation, class by
class, so providing `a.b` does not touch `a.b-client` or `a.b.impl`. A class with a name of its
own (`:gen-class :name`, `gen-class`, `gen-interface`) is matched to the namespace whose file
names it. Two limits: such a class is recognised only where it is named in the `ns` form or in a
top-level form, not inside `do` or `when` or in what a macro expands to; and the named classes of
provided JARs (a library's, or a provided `resources` target's) are not recognised at all. A class
that is not recognised is judged by where its file lies.

A provided library that ships Clojure source (most do) is compiled along with your code, so its
classes are left out in the same way: the namespaces found in the JARs that are left out count as
provided. The exception is a namespace that something you keep provides too, because another JAR
bundles a copy or because you have your own file for it. Your application has that namespace
whether or not the provided library is there, so its classes stay.

One thing to know when the provided library ships source and the place your JAR runs supplies it
as source too. Compiled code can refer to a library's classes by name: a `defrecord` that
implements one of its protocols inline, an `instance?` check, a type hint, an `:import` of one
of its records. Those classes exist only once the library has been loaded, and compiled code that
names them fails with `NoClassDefFoundError` if they are not on the classpath as class files.
Before 0.4.0 the library's compiled classes were left in the JAR by mistake, which hid this.
Either have the library supplied compiled (as Clojure itself is), or do not provide it.

## Complete Example: Web Application

Here's a complete example of a web application that uses provided dependencies:

### Directory Structure
```
myapp/
├── BUILD
├── 3rdparty/
│   └── jvm/
│       └── BUILD
└── src/
    └── myapp/
        ├── BUILD
        ├── core.clj
        └── handler.clj
```

### 3rdparty/jvm/BUILD
```python
# Provided by the servlet container at runtime
jvm_artifact(
    name="servlet-api",
    group="javax.servlet",
    artifact="javax.servlet-api",
    version="4.0.1",
)

# Included in the JAR
jvm_artifact(
    name="compojure",
    group="compojure",
    artifact="compojure",
    version="1.7.0",
)
```

### src/myapp/BUILD
```python
clojure_sources(
    name="lib",
    dependencies=[
        "//3rdparty/jvm:servlet-api",  # Needed to compile
        "//3rdparty/jvm:compojure",    # Included in JAR
    ],
)

clojure_deploy_jar(
    name="app",
    main="myapp.core",
    dependencies=[
        ":lib",
        "//3rdparty/jvm:servlet-api",
        "//3rdparty/jvm:compojure",
    ],
    # Only servlet-api is provided by the container
    provided=["//3rdparty/jvm:servlet-api"],
)
```

### src/myapp/handler.clj
```clojure
(ns myapp.handler
  (:require [compojure.core :refer :all])
  (:import [javax.servlet.http HttpServlet HttpServletRequest HttpServletResponse]))

(defn handle-request [^HttpServletRequest request ^HttpServletResponse response]
  ;; Uses both servlet-api (provided) and compojure (bundled)
  ...)
```

### src/myapp/core.clj
```clojure
(ns myapp.core
  (:require [myapp.handler])
  (:gen-class))

(defn -main [& args]
  (println "Starting application..."))
```

### Building and Deploying

```bash
# Package the application
pants package src/myapp:app

# Result: dist/src.myapp/app.jar
# - Contains: myapp classes, compojure, and all their dependencies
# - EXCLUDES: servlet-api (provided by Tomcat/Jetty)
```

## First-Party Provided Dependencies

Provided dependencies also work with first-party Clojure code. This is useful when building libraries with optional platform-specific implementations:

```python
# Platform interface (provided for implementations)
clojure_source(
    name="platform-interface",
    source="interface.clj",
)

# AWS-specific implementation
clojure_source(
    name="aws-impl",
    source="aws_impl.clj",
    dependencies=[":platform-interface"],
)

# Lambda function that uses the interface
clojure_deploy_jar(
    name="lambda",
    main="mylambda.core",
    dependencies=[":aws-impl", ":platform-interface"],
    # Interface is provided by the platform layer at runtime
    provided=[":platform-interface"],
)
```

## Verification

To verify what's included in your JAR:

```bash
# Build the JAR
pants package src/myapp:app

# List contents
unzip -l dist/src.myapp/app.jar | grep -i servlet
# Should return empty if servlet-api was correctly excluded

# Or use jar command
jar tf dist/src.myapp/app.jar | grep -i servlet
# Should return empty
```

## Common Pitfalls

### 1. Naming a Target the JAR Would Not Contain

```python
clojure_deploy_jar(
    name="app",
    dependencies=[":handler"],    # nothing here leads to servlet-api
    provided=[":servlet-api"],    # so this has no effect, and Pants warns
)
```

If `:handler` imports a servlet class, dependency inference already leads to `:servlet-api` and
this is fine. If nothing does, add it to `dependencies` so that the code compiles against it.

### 2. Expecting a Shared Dependency to Be Left Out

If `lib-a` is provided and depends on `lib-b`, `lib-b` is left out only when nothing you keep
needs it. If your own code, or a library you keep, also depends on `lib-b`, it stays. To leave it
out regardless, name it in `provided` too.

### 3. Using with Runtime-Required Dependencies

Don't mark dependencies as provided if they're actually needed at runtime. This will cause `ClassNotFoundException` at runtime.

## Troubleshooting

### ClassNotFoundException at Runtime

If you get `ClassNotFoundException` for a class that should be provided:

1. Verify the runtime environment actually provides that library
2. Check the version compatibility between your code and the provided library
3. Ensure the library is on the runtime classpath

`pants run` of the target runs the JAR as it is, so provided classes are missing there too. If
they are needed to start the application, run it where they are supplied, or give it a second
`clojure_deploy_jar` without `provided` to run on your machine.

### JAR Still Contains Excluded Dependencies

If dependencies marked as provided still appear in the JAR:

1. Verify the syntax in `provided` field
2. Run `pants dependencies src/myapp:app` to check the dependency graph
3. Check whether something you keep also depends on it. A dependency of a provided target stays in the JAR
   when the rest of the application reaches it some other way; name it in `provided` to leave it out regardless

### AOT Compilation Fails

If AOT compilation fails with `ClassNotFoundException`:

1. Ensure the provided dependency is one the deploy JAR depends on, in `dependencies` or through them
2. Check that the dependency is correctly resolved in your lockfile
3. Verify the namespace declarations in your Clojure files

## See Also

- [AOT Compilation and Deploy JARs](./aot_compilation.md) - General deploy JAR documentation
- [Pants JVM Documentation](https://www.pantsbuild.org/docs/jvm-overview) - Pants JVM support
- [Maven Dependency Scopes](https://maven.apache.org/guides/introduction/introduction-to-dependency-mechanism.html#dependency-scope) - Maven's "provided" scope
