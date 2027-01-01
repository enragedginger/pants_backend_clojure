# Third-Party Clojure Dependency Inference

When your code requires a namespace of a library, such as `clojure.data.json`, Pants finds the
`jvm_artifact` (or [`clojure_git_dep`](../README.md#clojure_git_dep)) that has it and adds the
dependency. You do not write it in a BUILD file:

```python
# BUILD
jvm_artifact(
    name="data-json",
    group="org.clojure",
    artifact="data.json",
    version="2.5.1",
)
```

```clojure
(ns myproject.api
  (:require [clojure.data.json :as json]))
```

```python
# src/myproject/BUILD
clojure_sources()
```

This needs the lockfile of the resolve. Generate it when you start, and again after you add, change
or remove a `jvm_artifact` or change `[jvm].resolves`:

```bash
pants generate-lockfiles
```

To see what Pants has found, run `pants dependencies src/myproject/api.clj`.

## How It Works

Pants lists the contents of the JAR of each `jvm_artifact` in the resolve, and works out which
namespaces it has. It keeps the result for each JAR, across runs.

### Resolution Strategy

When you require a namespace, Pants follows this resolution order:

1. **First-party sources** - Checks whether a `.clj` or `.cljc` file in the same resolve declares that
   namespace and sits at the path `require` loads it from (`my-app.core` in `my_app/core.clj`)
2. **`packages` field** - Checks the [patterns](#manual-namespace-declarations) declared on
   `jvm_artifact` targets. If any pattern matches the namespace, the artifacts that declare it are the
   answer and the JARs are not consulted
3. **Automatic JAR analysis** - Otherwise, looks for the namespace in the JARs of the resolve's
   `jvm_artifact` targets
4. **Not found** - If none match, no dependency is inferred, and the code fails when it is loaded

## Advanced Features

### Multiple Resolves

Each resolve has its own namespaces, so it can have its own version of a library:

```toml
# pants.toml
[jvm]
default_resolve = "java17"

[jvm.resolves]
java17 = "locks/jvm/java17.lock"
java21 = "locks/jvm/java21.lock"
```

A target with no `resolve` field is in `[jvm].default_resolve`. That is `jvm-default` unless you set
it, so set it if you give your resolves other names. For a target that is in both resolves, write
`resolve=parametrize("java17", "java21")`, on `jvm_artifact` targets too.

### Manual Namespace Declarations

You can declare that an artifact provides a namespace using the `packages` field:

```python
jvm_artifact(
    name="cheshire",
    group="cheshire",
    artifact="cheshire",
    version="5.11.0",
    packages=["cheshire.**"],  # Matches cheshire and all sub-namespaces
)
```

A pattern is a claim, and it wins outright: every namespace it matches is provided by this
artifact, whatever any JAR in the resolve contains. JARs are consulted only for namespaces that
no pattern matches.

- `cheshire.core` matches that one namespace.
- `cheshire.**` matches `cheshire` and every namespace under it.
- When patterns nest, the most specific one wins: with `ring.**` on one artifact and
  `ring.util.**` on another, `ring.util.codec` comes from the second.
- Two artifacts that declare the same pattern both claim the namespace, and it is reported as
  ambiguous (see below). Pants does not pick one for you.

A pattern and a required namespace match whichever of them is written with dashes:
`packages=["my-lib.**"]` covers a require of `my_lib.core`, because both name the file
`my_lib/core.clj`.

Setting `packages` does not stop Pants reading the artifact's own JAR. Namespaces in the JAR
that none of its patterns cover are still found, so you only need a pattern for the namespaces
you want to settle. (`packages` is the same field Pants' Java inference uses; a pattern written
for Java packages does not cost the artifact its Clojure namespaces. The reverse does not hold:
for Java classes, Pants maps an artifact with no `packages` to everything under its group, and
setting `packages` replaces that default. Where that default gives a class several owners, as it
does for artifacts that share a group, Clojure inference looks in their JARs and keeps those that
have the class. Where it finds no owner, as for `org.quartz.Job` in `org.quartz-scheduler:quartz`,
Clojure inference looks in the JARs of all the resolve's `jvm_artifact` targets.)

Keep a pattern as narrow as what the artifact owns. Because a claim wins over every JAR, a broad
one takes namespaces that belong to other libraries, and nothing warns you: `packages=["clojure.**"]`
on `org.clojure/clojure` would make that artifact the provider of `clojure.data.json` and
`clojure.tools.logging` too. Write `clojure.lang.**` if that is what you mean.

### How a JAR's namespaces are found

A JAR provides a namespace if it has an entry at the path `require` loads that namespace from.
For `my-lib.core` that is `my_lib/core.clj`, `my_lib/core.cljc` or, in an AOT-compiled JAR,
`my_lib/core__init.class`. The text of the files is not read, so it does not matter how a
library writes its `ns` form.

Entries that `require` never loads are ignored: anything under `META-INF/`, a root-level
`project.clj` or `data_readers.clj(c)`, and any file whose path has a dot or a dash in it other
than the extension (such as everything under `clj-kondo.exports/`).

### Ambiguous Namespaces

Some JARs bundle code from other libraries. Some ClojureScript releases, for example (1.10.x
and 1.11.4 among them), contain a compiled copy of `clojure.data.json`, so a resolve with one of
those and `org.clojure/data.json` has two artifacts that provide that namespace. When more than one
artifact provides a required namespace, Pants infers no dependency and warns, naming the
artifacts:

```
[WARN] The target src:api requires `clojure.data.json`, but Pants cannot safely infer a
dependency because more than one target owns this namespace, so it is ambiguous which to use:
['3rdparty/jvm:clojurescript', '3rdparty/jvm:data-json'].
...
```

**Resolution for the whole repository:** put a `packages` pattern on the artifact that really
owns the namespace. Every target that requires it then gets that artifact, with no warning:

```python
jvm_artifact(
    name="data-json",
    group="org.clojure",
    artifact="data.json",
    version="2.5.1",
    packages=["clojure.data.json.**"],  # data.json owns this, not the JAR that bundles a copy
)
```

Put the pattern on the owner, not on the JAR that bundles the copy: a pattern says what an
artifact provides, and cannot say what it does not.

**Resolution for one target:** name the artifact you want in that target's `dependencies`:
```python
clojure_source(
    name="api",
    source="api.clj",
    dependencies=["3rdparty/jvm:data-json"],  # Explicit choice
)
```

## Troubleshooting

### Namespace not being inferred

- Is the artifact a `jvm_artifact` target, in the same resolve as the code? The namespaces of a JAR
  that is only a dependency of another are not looked at.
- Have you run `pants generate-lockfiles` since you added it?
- Does a file of your own declare the same namespace, in the same resolve? That one is taken.

### The wrong artifact is inferred

Check whether a `packages` pattern on another artifact matches the namespace, such as `clojure.**`.
Narrow it to what that artifact owns: see [above](#manual-namespace-declarations).

### "The lockfile ... does not exist" or "cannot be read"

Inferring the dependencies of a Clojure file needs the lockfile of that file's resolve: the
lockfile says which JARs the resolve has. If it is missing or damaged, anything that needs the
dependencies of a Clojure target in that resolve (`dependencies`, `peek`, `test`, `check`, ...)
stops with an error naming the resolve and its lockfile, and
`pants generate-lockfiles --resolve=<name>` fixes it. The lockfiles of resolves that no Clojure
target uses are never read.

A `jvm_artifact` whose local `jar=` file is missing stops inference for its resolve in the same
way, with an error naming the path.

### "clj-kondo failed ... while analysing namespaces in ..."

To know which file provides a namespace, inference reads every Clojure file in the resolve of the
target it is working on. If clj-kondo cannot analyse one of them, nothing in that resolve can be
inferred, and the error names the files it was reading and shows clj-kondo's output. A file with a
syntax error does not cause this: it is still analysed.

### "Could not read the JAR of ..."

Pants could not list the contents of one artifact's JAR, so it does not know which namespaces
the artifact provides, and requiring one of them infers nothing. Everything else carries on.
If the artifact does provide Clojure namespaces, name them in its `packages` field.
