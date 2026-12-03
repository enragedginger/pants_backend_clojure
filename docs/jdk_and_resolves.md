# JDKs and resolves

A resolve does not choose a JDK. A resolve picks the lockfile; the JDK comes from `[jvm].jdk`,
or from the `jdk` field on a target. This is how Pants treats every JVM target, not something
this plugin adds.

Most repositories set `[jvm].jdk` once and never set the field. The example projects here set
`jdk` on every target only because they keep two resolves, `java17` and `java21`, side by side
and each must run on the JDK it is named after.

## Why Pants works this way

Pants does not state a reason. This is our reading of its source and docs (Pants 2.33.2):

- A JVM lockfile is the same list of jars on any JDK, so nothing ties a resolve to one. The
  lockfile code never looks at the JDK.
- Python is the same in practice: `[python].resolves_to_interpreter_constraints` only affects
  how a lockfile is generated, because wheels differ by interpreter. Targets still take their
  interpreter from the global option or their own field.
- Where a classpath does need one version, Pants binds it to the resolve:
  `[scala].version_for_resolve`.
- The `jdk` field was added so that one resolve can be used with several JDKs, for example
  `jdk=parametrize(...)` on a test target.

## JDKs after 17 and nailgun

Pants does not support nailgun on JDKs later than 17
([pantsbuild/pants#20603](https://github.com/pantsbuild/pants/issues/20603)). With nailgun on,
`javac` for the `java21` example targets never finishes, so `pants.toml` in this repository
turns nailgun off. The plugin's own JVM processes never use nailgun.
