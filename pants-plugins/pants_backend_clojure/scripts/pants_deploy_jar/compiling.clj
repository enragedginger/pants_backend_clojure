;; Compiling the application, and finding out which class starts it
;;
;; Compiling the main namespace compiles everything that it loads. Two functions of Clojure are wrapped for it: `load`, to
;; keep the classes of provided code apart, and `gen-class`, to know what classes the main namespace makes.

(ns pants-deploy-jar.compiling
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [pants-deploy-jar.files :refer [files-in files-of-jar names-in namespace-path path-of source?]]
            [pants-deploy-jar.messages :refer [fail! warn! what-was-thrown]]
            [pants-deploy-jar.settings :refer [settings]])
  (:import (clojure.lang Var)))

(defn- own-jars [] (take (:own-jars-count settings) (:uber-jars settings)))

;; ---------------------------------------------------------------------------
;; Your source, and not a library's class
;; ---------------------------------------------------------------------------

(defn- prefer-own-sources!
  "Have Clojure load your source where a library has a class of the same namespace: it loads whichever is newer. Some of your
  sources can be in JARs, as files among `resources` are. Those move to src, unless their JAR has the class as well."
  []
  (doseq [:let [compiled-in (fn [jars] (into #{} (comp (remove source?) (keep namespace-path)) (names-in jars)))
                compiled-somewhere (compiled-in (concat (:uber-jars settings) (:left-out-jars settings)))]
          jar (own-jars)
          :let [compiled-here (compiled-in [jar])]
          ;; In order of name: of a .clj and a .cljc, Clojure loads the first.
          {:keys [name open]} (sort-by :name (files-of-jar jar))
          :let [path (namespace-path name)
                target (io/file "src" name)]
          :when (and (source? name)
                     (compiled-somewhere path)
                     (not (compiled-here path))
                     (not-any? #(.exists (io/file "src" (str path %))) [".clj" ".cljc"]))]
    (io/make-parents target)
    (with-open [in (open)] (io/copy in target)))
  (let [year-2100 4102444800000]
    (doseq [dir ["src" "provided-src"], file (files-in dir)]
      (.setLastModified (io/file dir file) year-2100))))

;; ---------------------------------------------------------------------------
;; What is provided
;; ---------------------------------------------------------------------------

(defn- provided-paths
  "The sources in provided-src, and the namespaces of the JARs that are left out. But not one that something kept has too: a
  kept JAR can bundle the same library, and then that is what the application runs with."
  []
  (let [kept (into #{} (keep namespace-path) (concat (files-in "src") (names-in (:uber-jars settings))))]
    (-> #{}
        (into (comp (keep namespace-path) (remove kept)) (names-in (:left-out-jars settings)))
        (into (keep namespace-path) (files-in "provided-src")))))

(defn- keep-provided-classes-apart!
  "Have the compiler write the classes of each file that is `provided?` to provided-classes."
  [provided?]
  (alter-var-root
   #'load
   (fn [load]
     (fn [& paths]
       (doseq [^String path paths
               ;; As `load` itself has it: a path without a slash is relative to the current namespace.
               :let [path (if (str/starts-with? path "/") path (str (#'clojure.core/root-directory (ns-name *ns*)) "/" path))]]
         (binding [*compile-path* (if (provided? (subs path 1)) "provided-classes" "classes")]
           (load path)))))))

(defn- warn-of-direct-linking-to-provided! []
  ;; A direct-linked call names the class of the function called.
  (when-let [left-out (and (:direct-linking settings) (seq (files-in "provided-classes")))]
    (warn! "`direct_linking` is on, and " (count left-out) " class files of provided namespaces were compiled from source "
           "and left out of the jar. Compiled code in the jar that calls a function of those namespaces calls "
           "its class by name. Where the jar runs, those namespaces therefore have to be there compiled, from "
           "this same source: loaded from source, their classes are not found by the jar's code "
           "(NoClassDefFoundError). Turn `direct_linking` off unless the place the jar runs supplies them "
           "compiled.")))

;; ---------------------------------------------------------------------------
;; `aot_namespaces`
;; ---------------------------------------------------------------------------

(defn- refuse-aot-namespaces! [namespaces why]
  (when (seq namespaces)
    (fail! "`aot_namespaces` names " (str/join ", " (map #(str "`" % "`") namespaces)) ". " why)))

(defn- check-aot-namespaces!
  "Before the compile, which can take long, and would stop at the first that is missing."
  [provided?]
  (let [there? (fn [n] (some #(io/resource (str (path-of n) %)) [".clj" ".cljc" "__init.class"]))]
    (refuse-aot-namespaces! (remove there? (:aot-namespaces settings))
                            (str "Neither the code nor the libraries that the target depends on have that. Pants infers no "
                                 "dependency from the field. Check the spelling, and put what `main` does not lead to in "
                                 "`dependencies`."))
    (refuse-aot-namespaces! (filter (comp provided? path-of) (:aot-namespaces settings))
                            "The `provided` field leaves that out of the jar. Take it out of one of the two.")))

(defn- check-aot-namespaces-compiled! []
  ;; `require` takes `my_app.core` for a name of its own, and loads the file of `my-app.core` once more.
  (refuse-aot-namespaces! (remove (comp find-ns symbol) (:aot-namespaces settings))
                          (str "The file that has it declares another namespace. Name it as the file does, with a dash where "
                               "that has one."))
  (let [;; A library that ships its classes is not compiled here.
        compiled (into #{} (comp (remove source?) (keep namespace-path)) (concat (files-in "classes") (names-in (:uber-jars settings))))]
    (refuse-aot-namespaces! (remove (comp compiled path-of) (:aot-namespaces settings))
                            (str "The compile wrote no classes for that. That is so when a namespace is loaded before the "
                                 "compile begins, as by a `user.clj` that the target depends on."))))

;; ---------------------------------------------------------------------------
;; The main class
;; ---------------------------------------------------------------------------

(def ^:private generated-classes "The options of each `gen-class`, and the namespace it is :in." (atom []))

(defn- note-generated-classes! []
  (alter-var-root
   #'gen-class
   (fn [macro]
     (fn [form env & options]
       (swap! generated-classes conj
              (into {:in (ns-name *ns*) :impl-ns (ns-name *ns*) :prefix "-"} (map vec) (partition 2 options)))
       (apply macro form env options)))))

(defn- main-function-defined?
  "Whether the function is there that the main method of a generated class calls."
  [impl-ns function]
  (try
    (require impl-ns)
    (catch Throwable e
      (fail! "`:gen-class` names `" impl-ns "` as its `:impl-ns`, and that namespace cannot be loaded:\n\n"
             (what-was-thrown e))))
  (when-let [^Var found (get (ns-interns impl-ns) function)]
    (.isBound found)))

(defn- main-class
  "The class that the main namespace's :gen-class makes. Stops the build, or warns, when the jar cannot be started with it."
  [main-ns]
  (let [candidates (filter #(= main-ns (:in %)) @generated-classes)
        ;; The class to start is one with a main method, if there is one.
        entry (or (first (filter :main candidates)) (first candidates))
        class-name (str (:name entry))
        impl-ns (some-> (:impl-ns entry) str symbol)
        function (symbol (str (:prefix entry) "main"))
        where (if (= impl-ns main-ns) "" (str " in `" impl-ns "`"))
        problem (str "The main namespace `" main-ns "` has `:gen-class` but does not define `" function "`" where ", the function "
                     "that the `main` method of `" class-name "` calls. Started with `java -jar`, the jar would stop with \""
                     impl-ns "/" function " not defined\".")]
    (cond
      (nil? entry)
      (fail! "The main namespace `" main-ns "` has no `:gen-class`, so compiling it makes no class for the jar to start.\n\n"
             "Add one to its `ns` form:\n\n"
             "(ns " main-ns "\n  (:gen-class))\n\n"
             "(defn -main [& args]\n  ...)\n\n"
             "Or set `main=\"clojure.main\"` on the target, for a jar that is not compiled ahead of time and is started "
             "with `java -jar app.jar -m " main-ns "`.")

      ;; No main method was asked for. Said in so many words, that is the user's business.
      (not (:main entry))
      (when-not (contains? entry :main)
        (warn! "The main namespace `" main-ns "` makes the class `" class-name "` with a `(gen-class ...)` form that does "
               "not say `:main true`, so the class has no `main` method and the jar cannot be started with `java -jar`. "
               "Add `:main true` to the form, or `:main false` if the class is not meant to be started."))

      (main-function-defined? impl-ns function)
      nil

      ;; A class that implements or extends something is of use without being started: a
      ;; handler that a platform calls, say. Any other can do nothing but be started.
      (some entry [:implements :extends :methods])
      (warn! problem " If the class is not meant to be started (it is used through what it implements or extends), add "
             "`:main false` to the `:gen-class` to say so.")

      :else
      (fail! problem "\n\nDefine it" where ":\n\n"
             "(defn " function " [& args]\n  ...)\n\n"
             "If the class is not meant to be started, add `:main false` to the `:gen-class`."))
    class-name))

;; ---------------------------------------------------------------------------

(defn compile!
  "Compile the main namespace with all that it requires, and then `aot_namespaces`. Returns the name of the class that
  starts the jar."
  []
  (let [main-ns (symbol (:main-ns settings))
        provided? (provided-paths)]
    (check-aot-namespaces! provided?)
    (prefer-own-sources!)
    (keep-provided-classes-apart! provided?)
    (note-generated-classes!)
    (binding [*compile-files* true
              ;; nil is the compiler's own defaults, whatever options the JVM was given for other uses.
              *compiler-options* (when (:direct-linking settings) {:direct-linking true})]
      (compile main-ns)
      ;; Not with `compile`. That loads again what is loaded already, which defines its protocols and records anew under
      ;; those that were compiled against them. What `require` loads is compiled as well.
      (run! (comp require symbol) (:aot-namespaces settings)))
    (check-aot-namespaces-compiled!)
    (warn-of-direct-linking-to-provided!)
    (main-class main-ns)))
