# Deploy JARs compared with those of Leiningen and tools.build

A `clojure_deploy_jar` is what others call an uberjar: one JAR with your code, compiled ahead of time, and all
of its dependencies. [AOT compilation](./aot_compilation.md) describes how the plugin makes it. This is how the
result differs from what Leiningen and tools.build make, for those who come from one of them.

| | Leiningen | tools.build | `clojure_deploy_jar` |
|---|---|---|---|
| Dependencies from | Leiningen | tools.deps | Pants, from its lockfile |
| Compiles | what `:aot` names | what `:ns-compile` names, or all | `main`, and what `aot_namespaces` names |
| Your source files in the JAR | yes, unless `:omit-source` | if the build script copies them | yes |
| Of a file that several have | the last, in the order of merging | the first, in an order that `uber` does not promise | the first: compiled classes, your files, your JARs, libraries in the order of the classpath |
| Files that are merged | `META-INF/services`, `data_readers` and what you add | those, licences and notices, and what you add | those, licences and notices, Log4j 2 plugins |
| Left out of the JAR | the `:provided` profile, or one with `^{:pom-scope :provided}` | a second basis, by hand | the `provided` field |
| Direct linking | `-Dclojure.compiler.direct-linking=true` in the `:uberjar` profile | `:compile-opts` | `direct_linking=True` |
| Without compiling | no `:aot` | no `compile-clj` | `main="clojure.main"` |

## One copy of each class

Compiling a namespace compiles everything that it requires, libraries included. So there can be two copies of a
library's class: the one in its JAR, and one that was just compiled. If the wrong one gets into the JAR, or both are
loaded, a protocol is no longer the one that a record implements:

```
java.lang.IllegalArgumentException: No implementation of method: :my-method
of protocol: #'some.lib/MyProtocol found for class: some.lib.SomeRecord
```

A deploy JAR has one copy of each class, and the choice is always the same:

- A library that ships compiled classes, with no source or with source that is older, is loaded from its classes
  during the compile, and the compiler does not write them again. The JAR gets the library's copy.
- A library that ships only source is compiled along with your code. The JAR gets those classes.
- If the compile writes a class that a library's JAR has as well, the JAR gets the one that was compiled, for the
  rest of your code was compiled against it.

Leiningen can delete classes that are not of your project (`:clean-non-project-classes`). It goes by the directories of
your sources, and so deletes the class of `(:gen-class :name com.example.Main)` if you have no `com/example/`. Nothing of the
kind is needed here.
