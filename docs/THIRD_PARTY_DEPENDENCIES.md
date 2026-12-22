# Third-Party Clojure Dependency Inference

## Overview

The Clojure Pants backend supports **automatic dependency inference for third-party Clojure libraries**. When you require a namespace from a third-party JAR (like `[clojure.data.json :as json]`), Pants automatically infers the dependency on the corresponding `jvm_artifact` target.

This eliminates the need to manually specify `dependencies` in your BUILD files for third-party Clojure libraries!

## Quick Start

### Step 1: Generate Lock Files

Ensure you have JVM lockfiles generated for your project:

```bash
pants generate-lockfiles ::
```

This creates lockfiles like:
```
3rdparty/jvm/default.lock
3rdparty/jvm/java17.lock
```

Third-party dependency inference works automatically after this step — no additional commands needed. Pants analyzes the JARs of your `jvm_artifact` targets at build time to discover which Clojure namespaces they provide.

### Step 2: Write Clojure Code

Now you can require third-party namespaces without manual dependencies:

```clojure
(ns myproject.api
  (:require [clojure.data.json :as json]       ; Auto-inferred!
            [clojure.tools.logging :as log]))   ; Auto-inferred!

(defn process-request [data]
  (log/info "Processing request")
  (json/write-str data))
```

### Step 3: No BUILD File Changes Needed!

**Before** (manual dependencies required):
```python
clojure_source(
    name="api",
    source="api.clj",
    dependencies=[
        "3rdparty/jvm:data-json",      # Had to specify manually
        "3rdparty/jvm:tools-logging",  # Had to specify manually
    ],
)
```

**After** (automatic inference):
```python
clojure_source(
    name="api",
    source="api.clj",
    # No dependencies field needed!
)
```

Or even simpler with the generator target:
```python
# BUILD file
clojure_sources()  # That's it!
```

### Step 4: Build/Test as Normal

```bash
pants check ::
pants test ::
pants package ::
```

Dependencies are automatically inferred!

## How It Works

### Architecture

1. **JAR Analysis** - Pants lists the contents of the JAR of each `jvm_artifact` target in the resolve of the file
   being inferred, and works out which Clojure namespaces it holds. The result is cached per JAR, across runs
2. **Dependency Inference** - When you build/test, Pants uses this analysis to automatically infer third-party dependencies

### Resolution Strategy

When you require a namespace, Pants follows this resolution order:

1. **First-party sources** - Checks whether a `.clj` or `.cljc` file in the same resolve declares that
   namespace and sits at the path `require` loads it from (`my-app.core` in `my_app/core.clj`)
2. **`packages` field** - Checks the patterns declared on `jvm_artifact` targets. If any pattern
   matches the namespace, the artifacts that declare it are the answer and the JARs are not consulted
3. **Automatic JAR analysis** - Otherwise, looks for the namespace in the JARs of the resolve's
   `jvm_artifact` targets
4. **Not found** - If none match, no dependency is inferred (will error at runtime)

This ensures that **local code always takes precedence** over third-party libraries, and that
what you declare in a BUILD file takes precedence over what Pants finds in a JAR.

## Advanced Features

### Multiple Resolves

If you use multiple JVM resolves (e.g., for different Java versions), the system handles them automatically:

```python
# pants.toml
[jvm]
resolves = { default = "3rdparty/jvm/default.lock", java17 = "3rdparty/jvm/java17.lock" }
```

Each resolve gets its own namespace mappings, so you can have different versions of the same library in different resolves.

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

This means it works with any Clojure library, whether it ships with source or only compiled bytecode.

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

**Checklist:**
1. Is the artifact in your lockfile? Check `3rdparty/jvm/*.lock`
2. Have you run `pants generate-lockfiles` after adding the dependency?
3. Is there a first-party file in the same resolve that declares the same namespace? (First-party takes precedence)
4. Is the artifact declared as a `jvm_artifact` target? Namespaces in JARs that are only transitive dependencies are not mapped

### The wrong artifact is inferred

Check whether a `packages` pattern on another artifact matches the namespace. A pattern takes
precedence over what any JAR contains, so a broad one (`clojure.**`) claims namespaces that
belong to other libraries. Narrow it to what that artifact owns.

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
inferred, and the error names the file and shows clj-kondo's output. A file with a syntax error
does not cause this (it is still analysed); a broken `.clj-kondo/config.edn` that Pants can see
is the usual reason.

### "Could not read the JAR of ..."

Pants could not list the contents of one artifact's JAR, so it does not know which namespaces
the artifact provides, and requiring one of them infers nothing. Everything else carries on.
If the artifact does provide Clojure namespaces, name them in its `packages` field.

### When to regenerate lockfiles

You should regenerate lockfiles when:

1. **Adding new dependencies** - Run `pants generate-lockfiles`
2. **Updating dependency versions** - Same as above
3. **Changing resolves** - If you modify your `jvm.resolves` configuration

## Examples

### Example 1: Simple API with JSON

```clojure
(ns myproject.api
  (:require [clojure.data.json :as json]))

(defn handler [request]
  {:status 200
   :body (json/write-str {:result "success"})})
```

**No BUILD file needed** (with `clojure_sources()` generator target)

### Example 2: Mixed First-Party and Third-Party

```clojure
(ns myproject.service
  (:require [myproject.util :as util]           ; First-party - inferred
            [clojure.data.json :as json]         ; Third-party - inferred
            [clojure.tools.logging :as log]))    ; Third-party - inferred

(defn process [data]
  (log/info "Processing" data)
  (util/validate data)
  (json/write-str data))
```

**BUILD file:**
```python
clojure_sources()  # All dependencies inferred automatically!
```

### Example 3: Multiple Namespaces from One Artifact

```clojure
(ns myproject.async
  (:require [clojure.core.async :as async]
            [clojure.core.async.impl.protocols :as protocols]))

(defn setup []
  (async/chan 10))
```

Both `clojure.core.async` and `clojure.core.async.impl.protocols` map to the same `core-async` artifact, so only one dependency is inferred.

## Comparison with deps.edn

If you're coming from a `deps.edn` workflow:

| Feature | deps.edn | Pants |
|---------|----------|-------|
| Third-party deps | Automatic | Automatic |
| First-party deps | Manual (aliases) | Automatic |
| Dependency management | git deps, Maven | Coursier lockfiles |
| Multi-project | Requires configuration | Built-in monorepo support |
| Incremental builds | Limited | Full dependency graph |
