;; The main class
;;
;; The jar's Main-Class is the class that the main namespace's :gen-class makes.
;; Which class that is, and whether it has a main method that will find a function
;; to call, is read from the namespace's source after it has compiled: so the
;; source is known to be readable, and the class files are there to look at.
;;
;; A message for the user leaves the build as a marked line that the Pants rule
;; picks out of this process's output: see `warn!` and `fail!`.

(ns deploy-jar.main-class
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [deploy-jar.files :refer [class-file-of fn-class-path resource-path source-file-of]]
            [deploy-jar.messages :refer [fail! warn!]]
            [deploy-jar.source :refer [gen-classes mentions? read-all-forms]]))

(defn main-function-defined?
  "Whether the function that a generated class's main method calls looks to be there.

  The main method calls the var <prefix>main of the :impl-ns. A defn of it compiles to a class
  of its own, and that class is the first thing looked for. A var made some other way, as in
  (def -main (partial run :x)), has no such class, so the name occurring in the namespace's
  source is taken as well. Where the source is not ours to read, or could not all be read, there
  is no telling, and the answer is yes: a wrong no would stop a build that works."
  [dir {:keys [impl-ns prefix]}]
  (let [function (str prefix "main")
        fn-class (str (fn-class-path (resource-path impl-ns)) "$" (clojure.lang.Compiler/munge function) ".class")
        source (source-file-of impl-ns)]
    (or (.isFile (io/file dir fn-class))
        (nil? source)
        (let [[forms all-read?] (read-all-forms source)]
          (or (not all-read?) (mentions? forms (symbol function)))))))

(defn validated-main-class
  "The class for the manifest's Main-Class: the one the main namespace's :gen-class makes.
  Stops the build, or warns, when the jar could not be started with it."
  [dir main-ns]
  (let [default (symbol (str/replace (str main-ns) "-" "_"))
        source (source-file-of main-ns)
        [forms all-read?] (if source (read-all-forms source) [[] false])
        candidates (gen-classes forms)
        ;; The class to start is one with a main method, if there is one.
        entry (or (first (filter :main candidates)) (first candidates))
        class-name (str (:name entry))
        function (str (:prefix entry) "main")
        where (if (= (str (:impl-ns entry)) (str main-ns)) "" (str " in `" (:impl-ns entry) "`"))]
    (cond
      ;; Nothing could be read, or not all of it: say nothing that the source may contradict.
      (and (nil? entry) (not all-read?))
      default

      ;; No gen-class to read, yet the class a plain (:gen-class) would make is there: made by a
      ;; gen-class inside another form (a `when`, a macro call), which is compiled all the same.
      (and (nil? entry) (.isFile (io/file dir (class-file-of default))))
      default

      (and (nil? entry) (mentions? forms 'gen-class))
      (fail! "The main namespace `" main-ns "` calls `gen-class` inside another form, where the class it makes cannot be "
             "read from the source, so the class to start the jar with is not known. Put `(:gen-class ...)` in the `ns` "
             "form, or the `(gen-class ...)` form at the top level of " (.getName source) ".")

      (nil? entry)
      (fail! "The main namespace `" main-ns "` has no `:gen-class`, so compiling it makes no class for the jar to start.\n\n"
             "Add one to its `ns` form:\n\n"
             "(ns " main-ns "\n  (:gen-class))\n\n"
             "(defn -main [& args]\n  ...)\n\n"
             "Or set `main=\"clojure.main\"` on the target, for a jar that is not compiled ahead of time and is started "
             "with `java -jar app.jar -m " main-ns "`.")

      (not (.isFile (io/file dir (class-file-of class-name))))
      (fail! "The `:gen-class` of the main namespace `" main-ns "` names the class `" class-name "`, but compiling the "
             "namespace did not make `" (class-file-of class-name) "`. Check that the `:gen-class` is in the "
             "`ns` form, or is a top-level `(gen-class ...)` form, of " (.getName source) ", where the compiler acts on it.")

      ;; No main method was asked for. Said in so many words, that is the user's business.
      (not (:main entry))
      (do
        (when-not (contains? (:stated entry) :main)
          (warn! "The main namespace `" main-ns "` makes the class `" class-name "` with a `(gen-class ...)` form that does "
                 "not say `:main true`, so the class has no `main` method and the jar cannot be started with `java -jar`. "
                 "Add `:main true` to the form, or `:main false` if the class is not meant to be started."))
        (symbol class-name))

      (main-function-defined? dir entry)
      (symbol class-name)

      ;; A class that implements or extends something is of use without being started: a
      ;; handler that a platform calls, say. Any other can do nothing but be started.
      (some (:stated entry) [:implements :extends :methods])
      (do
        (warn! "The main namespace `" main-ns "` has `:gen-class` but does not define `" function "`" where ", the function "
               "that the `main` method of `" class-name "` calls. Started with `java -jar`, the jar would stop with \""
               (:impl-ns entry) "/" function " not defined\". If the class is not meant to be started (it is used through "
               "what it implements or extends), add `:main false` to the `:gen-class` to say so.")
        (symbol class-name))

      :else
      (fail! "The main namespace `" main-ns "` has `:gen-class` but does not define `" function "`" where ", the function "
             "that the `main` method of `" class-name "` calls. Started with `java -jar`, the jar would stop with \""
             (:impl-ns entry) "/" function " not defined\".\n\n"
             "Define it" where ":\n\n"
             "(defn " function " [& args]\n  ...)\n\n"
             "If the class is not meant to be started, add `:main false` to the `:gen-class`."))))
