;; Compiles the libraries of a resolve for `pants test`. Its arguments are the directory to read from and the one to
;; write to.
;;
;; It reads
;;   wanted        the namespaces to compile, by line
;;   source        those to leave as source, by line, and patterns for them that end in `.**`
;;   dependencies  by line, a JAR and all those that it always comes with, for the lockfile says so
;; and writes
;;   classes.jar   the classes
;;   compiled.edn  what there is to know of them
;;
;; Libraries are loaded as they always are, by `require`, and compiled on the way: `load` is replaced by one that
;; compiles each namespace into a directory of its own, and keeps account of it in `precompile.known`.

(ns precompile.compile
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [precompile.class-files :refer [with-sorted-methods]]
            [precompile.known :refer [add-namespace! being-loaded known leave-as-source! need! note! required? set-known! with-being-loaded]]
            [precompile.names :refer [with-own-names]]
            [precompile.shared :refer [at-fault causes class-of jar-of munged path-of root-message run-step source-of
                                       surviving unmunged write-jar]]
            [precompile.watch :as watch])
  (:import (java.io File FileNotFoundException StringWriter)
           (java.nio.file Files)
           (java.util Arrays)))

;; ---------------------------------------------------------------------------
;; The classes
;; ---------------------------------------------------------------------------

(def ^:private written
  "The classes, by the directory that each would have been written to, and then by file name."
  (atom {}))

(def ^:private overwritten
  "The directories that got two different classes of one name."
  (atom #{}))

(defn write-class
  "Clojure's compiler calls this, as `change_compiler.clj` has it, where it would write a file."
  [class-name ^bytes content]
  (let [entry (str class-name ".class")
        ^bytes before (get-in @written [*compile-path* entry])]
    (when (and before (not (Arrays/equals before content))) (swap! overwritten conj *compile-path*))
    (swap! written assoc-in [*compile-path* entry] content)))

(defn- classes-of [n] (@written (str (:dir (@known n)))))

(defn- files-in
  "Files that are not from Clojure's compiler: a library can write classes of its own."
  [^File dir]
  (for [^File f (file-seq dir) :when (.isFile f)]
    [(str/replace (str (.relativize (.toPath dir) (.toPath f))) "\\" "/")
     (Files/readAllBytes (.toPath f))]))

;; ---------------------------------------------------------------------------
;; What the files of a namespace say
;; ---------------------------------------------------------------------------

(defn- shipped?
  "Whether a JAR has the classes of a namespace, and Clojure loads those and not the source."
  [n]
  (when-let [classes (class-of n)]
    (let [source (source-of n)]
      (or (nil? source)
          (> (clojure.lang.RT/lastModified classes (str (path-of n) "__init.class"))
             (clojure.lang.RT/lastModified source (str/replace (str source) #".*!/" "")))))))

(defn- differs-between-jars?
  "Whether several JARs have a namespace, and not with the same source. Which of them is loaded is for the classpath of a
  test to say, and that is not this one. In one JAR it is the `.clj` before the `.cljc`."
  [n]
  (let [all-of (fn [suffix] (enumeration-seq (.getResources (clojure.lang.RT/baseLoader) (str (path-of n) suffix))))
        one-of-each-jar (map first (vals (group-by jar-of (mapcat all-of [".clj" ".cljc"]))))]
    (and (next one-of-each-jar)
         (apply not= (map slurp one-of-each-jar)))))

;; ---------------------------------------------------------------------------
;; Who is at fault when a namespace does not load
;; ---------------------------------------------------------------------------

(defn- lacks-another? [thrown]
  (some #(or (instance? ClassNotFoundException %)
             (instance? NoClassDefFoundError %)
             (and (instance? FileNotFoundException %) (str/includes? (str %) "Could not locate")))
        (causes thrown)))

(defn- note-failure! [n thrown]
  (set-known! n :failed true)
  (when-not (:source (@known n)) (set-known! n :source (root-message thrown)))
  ;; Not a library that cannot be compiled, but one that lacks another: one that the resolve leaves out, or a namespace
  ;; that first-party code has.
  (when (lacks-another? thrown) (set-known! n :expected true)))

;; ---------------------------------------------------------------------------
;; Loading, and compiling on the way
;; ---------------------------------------------------------------------------

(def ^:private load-file-of "As it is before `-main` replaces it." load)

(def ^:private assertions-at-start
  "A file can turn assertions off, and Clojure then leaves them off for whatever is loaded next. What that is depends on
  the test. So here each namespace begins with them as they are at first, and a test that has such a file on its
  classpath is given no classes."
  *assert*)

(defn- turned-off? [] (not= *assert* assertions-at-start))

(defn- load-as-it-is! [^String path n]
  (with-own-names n #(binding [*compile-files* false] (load-file-of path))))

(defn- load-compiled! [^String path n ^File dir]
  (.mkdirs dir)
  (when-not (with-own-names n #(binding [*compile-files* true, *compile-path* (str dir)] (load-file-of path)))
    (throw (Exception. "it makes so many names that some may be those of another namespace"))))

(defn- load-shipped!
  "Loads a namespace whose JAR has its classes. It can make more classes as it is loaded, by `eval` say, and its names must
  not be those of the namespace that requires it: so it has names and a directory of its own too. If anything is
  written there, nothing may be compiled against it, for a test would not have those classes."
  [^String path n ^File dir]
  (set-known! n :shipped true)
  (set-known! n :jar (jar-of (class-of n)))
  (.mkdirs dir)
  (with-own-names n #(binding [*compile-files* true, *compile-path* (str dir)] (load-file-of path)))
  (when (or (@written (str dir)) (seq (files-in dir)))
    (leave-as-source! n "it makes classes as it is loaded that its JAR does not have")))

(defn- compile-or-load! [path n dir]
  (let [fresh? (nil? (watch/namespace-of n))
        failed? (fn [] (some #(:failed (@known %)) (:needs (@known n))))]
    (try
      (load-compiled! path n dir)
      (set-known! n :dir dir)
      (when (turned-off?) (leave-as-source! n "it turns assertions off"))
      (catch Throwable thrown
        (set-known! n :source (root-message thrown))
        ;; What needs a namespace that loads in no way does not load either.
        (when (failed?) (throw thrown))
        (when fresh? (remove-ns (unmunged n)))
        (load-as-it-is! path n)))))

(defn- why-left-as-source [n left-as-source?]
  (cond (left-as-source? n) "excluded"
        (nil? (some-> (source-of n) jar-of)) "it is not in a JAR"
        (differs-between-jars? n) "several JARs of the resolve have it, and they differ"))

(defn- load-namespace!
  [path n dir left-as-source?]
  (need! n)
  (when-let [by (being-loaded)]
    (when (turned-off?) (set-known! by :assertions-off true)))
  (let [again? (:dir (@known n))]
    (when-not again? (add-namespace! n))
    (with-being-loaded n
      (fn []
        (binding [*assert* assertions-at-start]
          (try
            (cond
              ;; With `:reload`. Its code can be other code the second time, and classes are loaded only once, so that
              ;; no classes do what the source does.
              again?
              (do (leave-as-source! n "it is loaded more than once") (load-as-it-is! path n))

              ;; Even with classes in its JAR, one to be left as source is no sure ground for others: first-party code may
              ;; have another version of it.
              (and (shipped? n) (not (left-as-source? n)))
              (load-shipped! path n dir)

              :else
              (if-let [why (why-left-as-source n left-as-source?)]
                (do (leave-as-source! n why) (load-as-it-is! path n))
                (compile-or-load! path n dir)))
            (watch/watch-changes! n)
            (catch Throwable thrown
              (note-failure! n thrown)
              (throw thrown))
            (finally
              (when (turned-off?) (set-known! n :assertions-off true)))))))))

(defn- part-name
  "The name of a file, as that of a namespace, that the current namespace loads by a path from its own directory."
  [path]
  (str (str/replace (munged (ns-name *ns*)) #"[^.]*$" "") (str/replace path "/" ".")))

(defn- replace-load!
  "For a path of a file that has a namespace, `load` is `load-namespace!` from now on."
  [scratch left-as-source?]
  (let [directories (atom 0)]
    (alter-var-root
     #'load
     (fn [_]
       (fn [& paths]
         (doseq [^String path paths]
           (let [n (str/replace (subs path 1) "/" ".")]
             ;; `require` gives the path from the root. A file that is part of a namespace is loaded by a path from there.
             (if (and (str/starts-with? path "/")
                      ;; Required by what it requires. Clojure throws, or does nothing if by itself.
                      (not (some #{path} @#'clojure.core/*pending-paths*))
                      (or (source-of n) (class-of n)))
               (load-namespace! path n (io/file scratch (str (swap! directories inc))) left-as-source?)
               (do
                 (when-let [by (being-loaded)]
                   (let [part (if (str/starts-with? path "/") n (part-name path))]
                     (when (left-as-source? part) (leave-as-source! by (str "a part of it is excluded: " part)))))
                 (load-file-of path))))))))))

(defn- load-all!
  "What they print goes nowhere. Those that do not load are known by then."
  [wanted comes-with]
  (let [loader (clojure.lang.RT/baseLoader)
        noting-loader (watch/noting-loader loader comes-with)
        set-context-loader! (fn [loader] (.setContextClassLoader (Thread/currentThread) loader))
        printed (StringWriter.)]
    (set-context-loader! noting-loader)
    (binding [*out* printed *err* printed]
      (doseq [n wanted :when (or (source-of (munged n)) (class-of (munged n)))]
        (with-bindings {#'*assert* assertions-at-start, clojure.lang.Compiler/LOADER noting-loader}
          (try (require n) (catch Throwable _)))
        ;; A library can set another, or none.
        (set-context-loader! noting-loader)))
    (set-context-loader! loader)))

;; ---------------------------------------------------------------------------
;; What can be told only when all are loaded
;; ---------------------------------------------------------------------------

(defn- note-what-is-referred-to!
  "What a namespace refers to without having asked for it: names it was given by a macro, and the JARs of the Java
  classes it imports."
  []
  (doseq [n (keys @known) :let [found (watch/namespace-of n)] :when found]
    (doseq [other (concat (vals (ns-aliases found)) (map #(.ns ^clojure.lang.Var %) (filter var? (vals (ns-refers found)))))
            :let [other (munged (ns-name other))] :when (not= other n)]
      (note! n :needs other))
    (doseq [c (vals (ns-imports found))]
      (when-let [jar (watch/jar-of-class c)] (note! n :jars jar))
      ;; An import runs, so it is not noticed as it is made, and what uses the class then does not look it up again.
      (when-let [maker (watch/maker-of-class c)]
        (when-not (required? n maker)
          (leave-as-source! n (str "it imports a class of " maker ", which it does not require")))))))

(defn- makers-of-classes
  "For each class, by its file name, the namespaces that it was written for."
  []
  (reduce (fn [makers [n entry]] (update makers entry (fnil conj #{}) n))
          {}
          (for [n (keys @known), entry (keys (classes-of n))] [n entry])))

(defn- owner-of
  "The namespace that a class is named by: `a/b$f.class` is of the namespace `a.b`, or else of a type `b` in the
  namespace `a`."
  [entry]
  (let [named (str/replace (re-find #"^[^$]*?(?=\$|__init\.class$|\.class$)" entry) "/" ".")]
    (if (or (@known named) (source-of named) (class-of named)) named (str/replace named #"\.[^.]*$" ""))))

(defn- clashing
  "The namespaces that have something which is defined twice.

  The class of a `defn` is named by its namespace and its name alone. So there are two of one name where a file defines
  a function a second time, or changes one of another namespace, and only one of them can be in a JAR. Both namespaces
  then stay as source, with all that needs them: some of that may have been compiled with what was changed, and a test
  need not have what changed it."
  [makers]
  (let [;; Whether a JAR has the class already, other than that of the one namespace that made it here.
        there? (fn [entry owner by]
                 (when-let [there (io/resource entry)]
                   (or (:shipped (@known owner)) (not= (jar-of there) (:jar (@known (first by)))))))]
    (concat @watch/changed
            (for [[n {:keys [dir]}] @known :when (and dir (@overwritten (str dir)))] n)
            (for [[entry by] makers
                  :let [owner (owner-of entry)]
                  :when (and (some #(not= owner %) by) (or (next by) (there? entry owner by)))
                  n (conj by owner)]
              n))))

(defn- leave-clashing-as-source! []
  ;; Not one that stays for another reason: that may be one to warn of.
  (doseq [n (clashing (makers-of-classes)) :when (and (@known n) (not (:source (@known n))))]
    (leave-as-source! n "it has something that is defined twice")))

;; ---------------------------------------------------------------------------
;; The result
;; ---------------------------------------------------------------------------

(defn- result
  "The :classes of each namespace that can be used, and the :report on all of them."
  []
  (let [known @known
        loaded (into #{} (map munged) (loaded-libs))
        why-source (fn [n]
                     (if (known n)
                       (:source (known n))
                       ;; Clojure loads its own specs, from source, as it starts, in every JVM. They hold no protocol,
                       ;; record or type to miss.
                       (when (and (loaded n) (not= n "clojure.core.specs.alpha") (source-of n) (not (shipped? n)))
                         "it was loaded, by a `user.clj` say, before libraries were compiled")))
        kept (surviving (into {} (for [[n {:keys [needs]}] known] [n (or needs #{})])) why-source)
        lost? (fn [n] (if (known n) (not (kept n)) (why-source n)))
        why-lost (fn [n] (or (why-source n) (some #(when (lost? %) (str "it needs " %)) (sort (:needs (known n))))))
        jar-of-namespace (fn [n] (or (:jar (known n)) (some-> (or (class-of n) (source-of n)) jar-of)))
        failed (into {} (for [[n {:keys [needs failed]}] known :when failed] [n needs]))
        named? (into (at-fault failed) (remove #(contains? failed %)) (keys known))
        classes (into (sorted-map)
                      (for [[n {:keys [dir]}] known :when (and dir (kept n))]
                        [n (into (sorted-map)
                                 (for [[entry content] (into (or (classes-of n) {}) (files-in dir))]
                                   [entry (if (str/includes? entry "/proxy$") (with-sorted-methods content) content)]))]))]
    {:classes classes
     :report {:compiled (into (sorted-map)
                              (for [[n files] classes :let [{:keys [order jar needs jars]} (known n)]]
                                [n {:order order
                                    :jar jar
                                    :needs (into (sorted-set) (filter classes) needs)
                                    :jars (disj (into (sorted-set) (remove nil?) (concat jars (map jar-of-namespace needs))) jar)
                                    :classes (vec (keys files))}]))
              :failed (into (sorted-map)
                            (for [[n {:keys [source expected]}] known
                                  :when (and source (not expected) (named? n))]
                              [n source]))
              :assertions-off (into (sorted-set) (keep :jar) (filter :assertions-off (vals known)))
              ;; Every one that was not compiled, those that are not at fault as well.
              :not-compiled (into (sorted-map)
                                  (for [n (into (set (keys known)) (mapcat :needs) (vals known)) :when (lost? n)]
                                    [n (why-lost n)]))}}))

(defn- left-as-source-by
  "Whether a namespace is to stay as source, by the lines of the file that says which."
  [lines]
  (let [[patterns names] ((juxt filter remove) #(str/ends-with? % ".**") (map munged lines))
        exactly (set names)
        under (map #(str/replace % #"\.\*\*$" "") patterns)]
    (fn [n] (or (exactly n) (some #(or (= n %) (str/starts-with? n (str % "."))) under)))))

(defn -main [in-dir out-dir]
  (run-step
   (fn []
     (let [lines (fn [file] (remove str/blank? (str/split-lines (slurp (io/file in-dir file)))))
           comes-with (into {} (for [line (lines "dependencies") :let [[jar & others] (str/split line #" ")]] [jar (set others)]))]
       (replace-load! (io/file out-dir "scratch") (left-as-source-by (lines "source")))
       (watch/watch-questions!)
       (watch/watch-case!)
       (watch/watch-classes!)
       (load-all! (map symbol (lines "wanted")) comes-with)
       (note-what-is-referred-to!)
       (leave-clashing-as-source!)
       (let [{:keys [classes report]} (result)]
         (write-jar (io/file out-dir "classes.jar") (apply merge {} (vals classes)))
         (spit (io/file out-dir "compiled.edn") (pr-str report)))))))
