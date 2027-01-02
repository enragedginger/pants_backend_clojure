;; Notices what a library looks at, or changes, while it is compiled. Here every library of the resolve is there, and
;; a test may have only some. So where the answer depends on that, the library stays as source, or its classes are used
;; only where the test has the same JARs.

(ns precompile.watch
  (:require [clojure.string :as str]
            [precompile.known :refer [being-loaded known leave-as-source! need! note! required? with-being-loaded]]
            [precompile.shared :refer [class-of jar-of munged source-of unmunged]])
  (:import (java.lang StackWalker StackWalker$StackFrame)
           (java.util Iterator)
           (java.util.concurrent ConcurrentHashMap)
           (java.util.function Function)
           (java.util.stream Stream)))

(def ^:private original-find-ns
  "`find-ns` as it is before `watch-questions!` replaces it, for what is asked here."
  find-ns)

(defn namespace-of [n] (original-find-ns (unmunged n)))

;; ---------------------------------------------------------------------------
;; Who asks
;; ---------------------------------------------------------------------------

(def ^:private at-start
  "The namespaces that are always there."
  (into #{} (map (comp munged ns-name)) (all-ns)))

(defn- caller-of
  "The namespace that has the code of a stack frame. The class of a function has the namespace before a `$`, and that
  of a record before a `.`. Code of Java has none: what comes back then is no namespace, and not in `known`."
  [^StackWalker$StackFrame frame]
  (let [caller (str/replace (.getClassName frame) #"\$.*" "")]
    (if (@known caller) caller (str/replace caller #"\.[^.]*$" ""))))

(defn- askers-in
  "`by`, and the namespaces that have the functions called on the way from its code to here. Nothing if its code is not
  being compiled but runs."
  [by ^Iterator frames]
  (loop [inner nil, askers #{by}]
    (if-not (.hasNext frames)
      askers
      (let [^StackWalker$StackFrame frame (.next frames)
            method (.getMethodName frame)
            caller (caller-of frame)]
        (cond (not= [(.getClassName frame) method] ["clojure.lang.Compiler" "compile1"])
              (recur method (if (and (@known caller) (not (at-start caller))) (conj askers caller) askers))
              (not= inner "eval") askers)))))

(defn- askers
  "The namespace whose code is being compiled where this is called from, by a macro say, and those that have the
  functions which that calls: they may keep the answer, and so give it to others that do not ask. None for a namespace
  that only runs what it has compiled: what that asks, it asks again as its classes are loaded."
  []
  (when-let [by (being-loaded)]
    (when-not (:shipped (@known by))
      (.walk (StackWalker/getInstance)
             (reify Function (apply [_ frames] (askers-in by (.iterator ^Stream frames))))))))

;; ---------------------------------------------------------------------------
;; Java classes
;; ---------------------------------------------------------------------------

(defn jar-of-class [^Class c]
  (some-> c .getProtectionDomain .getCodeSource .getLocation jar-of))

(defn noting-loader
  "A macro can ask whether some class is there, and expand to one thing or another, and code can name a class without
  an import. So the JAR of any class that is asked for while a namespace is compiled is one that its classes were
  compiled against, unless the library always comes with it: `comes-with` is a map of each JAR to those that it does.

  What the namespace being compiled has anyway is not held against a helper, though that may remember it: core.async,
  for one, looks up classes for whoever uses `go`, and would be left as source."
  [^ClassLoader loader comes-with]
  (let [always-with? (fn [n jar] (let [own (:jar (@known n))] (or (= own jar) (contains? (comes-with own) jar))))
        load-class (fn [^String class-name]
                     (let [found (.loadClass loader class-name)
                           by (being-loaded)]
                       (when-let [jar (when by (jar-of-class found))]
                         (when-not (always-with? by jar)
                           (doseq [n (askers) :when (not (always-with? n jar))] (note! n :jars jar))))
                       found))]
    (proxy [ClassLoader] [loader]
      (loadClass ([class-name] (load-class class-name)) ([class-name _] (load-class class-name))))))

;; ---------------------------------------------------------------------------
;; Questions about namespaces
;; ---------------------------------------------------------------------------

(defn- asks-for
  "Whether a namespace is loaded, and has some var, depends on what a test loads first. So one that asks this stays as
  source, unless it is of a namespace that it has itself required, or that is always there."
  [asked]
  (when (symbol? asked)
    (let [n (munged asked), by (being-loaded)]
      (when (and by (not (at-start n)) (not (required? by n)) (or (source-of n) (class-of n)))
        (doseq [asker (askers) :when (not (required? asker n))]
          (leave-as-source! asker (str "it asks whether " n " is loaded")))))))

(defn- asks-for-var [in sym]
  (when-let [n (and (symbol? sym) (namespace sym))]
    (let [in (if (symbol? in) (original-find-ns in) in)
          aliased (when in (get (ns-aliases in) (symbol n)))]
      (asks-for (if aliased (ns-name aliased) (symbol n))))))

(defn- asks-for-all []
  (doseq [asker (askers)] (leave-as-source! asker "it asks which namespaces are loaded")))

(def ^:private questions
  "What a function of `clojure.core` asks for, by its arguments. `all-ns` is not here: core.async goes through them all
  for each `go`, and none of it is in what that comes to."
  {#'ns-resolve (fn [in & more] (asks-for in) (asks-for-var in (last more)))
   #'resolve (fn [& more] (asks-for-var *ns* (last more)))
   #'find-var (fn [sym] (asks-for-var nil sym))
   #'loaded-libs asks-for-all
   #'find-ns asks-for
   #'the-ns asks-for
   #'ns-map asks-for
   #'ns-publics asks-for
   #'ns-interns asks-for
   #'ns-aliases asks-for
   #'ns-refers asks-for
   #'ns-imports asks-for})

(def ^:private makers
  "For each class that was made here, by its name, the namespace that was being loaded then."
  (atom {}))

(defn maker-of-class [^Class c] (@makers (.getName c)))

(defn watch-classes!
  "A record or type that a library defines is there only when that has been loaded: to look for its class is to ask that.
  The class loader of Clojure has such classes in a map. Imports are looked at when a namespace is done: see `compile.clj`."
  []
  (let [field (doto (.getDeclaredField clojure.lang.DynamicClassLoader "classCache") (.setAccessible true))
        ^ConcurrentHashMap classes (.get field nil)
        asks (fn [class-name]
               (when-let [maker (when (being-loaded) (@makers class-name))] (asks-for (unmunged maker))))
        watching (proxy [ConcurrentHashMap] []
                   (get [class-name] (when-let [found (.get classes class-name)] (asks class-name) found))
                   (put [class-name found]
                     (when-let [maker (being-loaded)] (swap! makers assoc class-name maker))
                     (.put classes class-name found)))]
    ;; Once before it is in use, so that all classes that it needs itself are loaded. Otherwise the JVM would ask it for
    ;; them while it loads them, and stop with a ClassCircularityError.
    (with-being-loaded "user" #(asks "no.such.Class"))
    (.set field nil watching)))

(defn- libs-in
  "The namespaces that an argument of `require` names."
  [prefix spec]
  (let [named #(munged (if prefix (str prefix "." %) %))]
    (cond (symbol? spec) [(named spec)]
          (and (sequential? spec) (symbol? (first spec)))
          (if (or (nil? (second spec)) (keyword? (second spec)))
            (when-not (some #{:as-alias} spec) [(named (first spec))])
            (mapcat #(libs-in (first spec) %) (rest spec))))))

(defn- before! [v f]
  (alter-var-root v (fn [original] (fn [& args] (apply f args) (apply original args)))))

(defn watch-questions! []
  ;; A namespace that is loaded already is not loaded again for the next that requires it, so what each needs is
  ;; noted here.
  (doseq [v [#'require #'use]]
    (before! v (fn [& specs] (doseq [spec specs, n (libs-in nil spec)] (need! n)))))
  (before! #'requiring-resolve (fn [sym] (when-let [n (namespace sym)] (need! (munged n)))))
  (doseq [[v asks] questions] (before! v asks)))

;; ---------------------------------------------------------------------------
;; `case`
;; ---------------------------------------------------------------------------

(defn- same-in-each-jvm? [x]
  (or (nil? x)
      (some #(instance? % x) [Number String Character Boolean clojure.lang.Named java.util.Date java.util.UUID])))

(defn- constants-of-case [clauses]
  (->> (take-nth 2 (if (odd? (count clauses)) (butlast clauses) clauses))
       (mapcat #(tree-seq coll? seq %))
       (remove coll?)))

(defn watch-case!
  "`case` has the hash codes of its constants in what it compiles to. The hash code of a class, which a macro can put
  there, is another one in each JVM, so that nothing would match."
  []
  (before! #'case
           (fn [_form _env _value & clauses]
             (when-let [by (being-loaded)]
               (when-not (every? same-in-each-jvm? (constants-of-case clauses))
                 (leave-as-source! by "it has a `case` whose constants differ from JVM to JVM"))))))

;; ---------------------------------------------------------------------------
;; Changes to another namespace
;; ---------------------------------------------------------------------------

(def changed
  "The namespaces that another one changed in a way that is compiled into what uses them, and those that did so."
  (atom #{}))

(defn- protocol-interface [x]
  ;; Only in the kinds of map that a protocol can be: a sorted map of strings throws if it is asked for a keyword.
  (when (some #(instance? % x) [clojure.lang.PersistentArrayMap clojure.lang.PersistentHashMap])
    (:on-interface x)))

(defn- compiled-in?
  "Whether the value of a var is in the classes of what uses it, so that those are right for one of two values only.
  A macro, an inlined function and a constant are. A protocol is, by its interface, and so is a function whose class has
  the name of the one before. Any other function is looked up as the code runs, and can be replaced."
  [{:keys [macro inline const]} before after]
  (let [[old new] (map class [before after])]
    (cond const true
          (protocol-interface before) (not= (protocol-interface before) (protocol-interface after))
          (= old new) false
          :else (or macro inline (= (some-> ^Class old .getName) (some-> ^Class new .getName))))))

(defn watch-changes!
  "Notices when another namespace changes what `n` has defined."
  [n]
  (doseq [^clojure.lang.Var v (some-> (namespace-of n) ns-interns vals)
          :when (and (var? v) (.hasRoot v))
          :let [defined-as (meta v), value (.getRawRoot v)]
          :when (or (:const defined-as) (fn? value) (protocol-interface value))]
    (add-watch v ::changed
               (fn [_ _ before after]
                 (let [by (being-loaded)]
                   (when (and (not= by n) (compiled-in? defined-as before after))
                     (swap! changed into (remove nil? [n by]))))))))
