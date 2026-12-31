;; Compiles the libraries of a resolve for `pants test`, or checks the result. `precompiled_libraries.py`
;; runs it for both, and says there what is compiled and what stays as source.
;;
;; Its arguments are the step, "compile" or "check", the directory to read from and the one to write to.

;; It runs in `user`, as code that it loads may expect. clj-kondo takes all scripts that do for one namespace.
#_{:clj-kondo/ignore [:duplicate-require]}
(require '[clojure.java.io :as io] '[clojure.string :as str])
(import '(clojure.asm ClassReader ClassVisitor ClassWriter MethodVisitor Opcodes)
        '(java.io File PushbackReader)
        '(java.lang StackWalker StackWalker$StackFrame)
        '(java.net URL)
        '(java.util.jar JarEntry JarFile JarOutputStream))

(let [[mode in-dir out-dir] *command-line-args*

      ;; As it is before "compile" replaces it, for what this script asks itself.
      namespace-named find-ns

      ;; A namespace is known here by its munged name, which is also what its files are named by.
      munged (fn [n] (str/replace (str n) "-" "_"))
      path-of (fn [n] (str/replace n "." "/"))
      resource-of (fn [n suffixes] (some #(io/resource (str (path-of n) %)) suffixes))
      source-of (fn [n] (resource-of n [".clj" ".cljc"]))
      class-of (fn [n] (resource-of n ["__init.class"]))
      jar-of (fn [^URL url] (second (re-find #"([^/]+\.jar)!/" (str url))))
      root-cause (fn [^Throwable thrown] (last (take-while some? (iterate #(.getCause ^Throwable %) thrown))))
      root-message (fn [^Throwable thrown]
                     (let [cause (root-cause thrown)
                           text (str/replace (str cause) #"\p{Cntrl}+" " ")]
                       (subs text 0 (min 300 (count text)))))

      lacks-another? (fn [thrown]
                       (let [causes (take-while some? (iterate #(.getCause ^Throwable %) thrown))]
                         (some #(or (instance? ClassNotFoundException %)
                                    (instance? NoClassDefFoundError %)
                                    (and (instance? java.io.FileNotFoundException %) (str/includes? (str %) "Could not locate")))
                               causes)))

      ;; Of `needs`, a map of namespace -> the namespaces it needs, those that can stay when
      ;; `lost?` cannot: whatever needs one that is lost is lost too.
      surviving (fn [needs lost?]
                  (loop [kept (into (sorted-map) (remove (comp lost? key)) needs)]
                    (let [less (into (sorted-map) (remove (fn [[_ ns]] (some #(or (lost? %) (and (needs %) (not (kept %)))) ns))) kept)]
                      (if (= (count less) (count kept)) (set (keys kept)) (recur less)))))

      ;; The class that `proxy` makes has its methods in the order in which the JVM lists those of
      ;; the class it extends, which is not always the same. This puts them in one that is.
      in-order (fn [^bytes content]
                 (let [reader (ClassReader. content)
                       writer (ClassWriter. 0)
                       methods (atom (sorted-set))]
                   (.accept reader
                            (proxy [ClassVisitor] [Opcodes/ASM4 writer]
                              (visitMethod [_ method desc _ _] (swap! methods conj [method desc]) nil)
                              (visitEnd []))
                            0)
                   (doseq [wanted @methods]
                     (.accept reader
                              (proxy [ClassVisitor] [Opcodes/ASM4]
                                (visitMethod [access method desc signature exceptions]
                                  (when (= wanted [method desc])
                                    (.visitMethod writer access method desc signature exceptions))))
                              0))
                   (.visitEnd writer)
                   (.toByteArray writer)))

      ;; The newest that Clojure's copy of ASM has. A visitor for an older one throws at the instructions that newer
      ;; versions of Clojure use, such as for a function that is given to Java as a `Predicate`.
      asm (some (fn [n] (try (.getInt (.getField Opcodes n) nil) (catch NoSuchFieldException _))) ["ASM6" "ASM5" "ASM4"])

      ;; The names of the classes that a class uses, of those for which `of-interest?` holds. For a class as a value,
      ;; Clojure's compiler has its name as a text, and looks that up. Other texts are only what the code says.
      classes-used (fn [^bytes content of-interest?]
                     (let [reader (ClassReader. content)
                           buffer (char-array (.getMaxStringLength reader))
                           ;; 7 is a class, and 8 a text.
                           constants (fn [kind]
                                       (into #{} (keep (fn [i]
                                                         (let [at (.getItem reader (int i))]
                                                           (when (and (pos? at) (= kind (aget (.b reader) (dec at))))
                                                             (str/replace (.readUTF8 reader at buffer) "/" ".")))))
                                             (range 1 (.getItemCount reader))))
                           looked-up (atom #{})
                           before (atom nil)]
                       (when (some of-interest? (constants 8))
                         (.accept reader
                                  (proxy [ClassVisitor] [(int asm)]
                                    (visitMethod [_ _ _ _ _]
                                      (proxy [MethodVisitor] [(int asm)]
                                        (visitLdcInsn [value] (reset! before value))
                                        (visitMethodInsn [_ owner method & _]
                                          (when (and (= owner "clojure/lang/RT") (= method "classForName") (string? @before))
                                            (swap! looked-up conj @before))
                                          (reset! before nil)))))
                                  0))
                       (filter of-interest? (into @looked-up (constants 7)))))

      ;; Always the same bytes for the same classes. The classes are newer than any source, for
      ;; `require` takes the newer of the two.
      write-jar (fn [file entries]
                  (io/make-parents file)
                  (with-open [jar (JarOutputStream. (io/output-stream file))]
                    (doseq [[^String entry content] (into (sorted-map) entries)]
                      (.putNextEntry jar (doto (JarEntry. entry) (.setTimeLocal (java.time.LocalDateTime/of 2099 1 1 0 0))))
                      (.write jar ^bytes content)
                      (.closeEntry jar))))]

  ;; A library can have started threads that keep the JVM alive, so that it has to be ended, also if this fails.
  (try
    (case mode
      ;; in-dir/wanted: the namespaces to compile, by line. in-dir/source: those to leave as source,
      ;; and patterns for them that end in `.**`. in-dir/dependencies: by line, a JAR and all those that it always
      ;; comes with, for the lockfile says so.
      ;; out-dir/classes.jar has the classes, out-dir/compiled.edn what there is to know of them.
      "compile"
      (let [lines (fn [file] (remove str/blank? (str/split-lines (slurp (io/file in-dir file)))))
            wanted (map symbol (lines "wanted"))
            [under exactly] ((juxt filter remove) #(str/ends-with? % ".**") (map munged (lines "source")))
            under (map #(subs % 0 (- (count %) 3)) under)
            exactly (set exactly)
            comes-with (into {} (for [line (lines "dependencies") :let [[jar & others] (str/split line #" ")]] [jar (set others)]))
            scratch (io/file out-dir "scratch")
            ;; By the directory that each would have been written to, and then by file name.
            written (atom {})
            ;; The directories that got two different classes of one name.
            overwritten (atom #{})
            _ (intern (create-ns 'precompile) 'write-class
                      (fn [class-name ^bytes content]
                        (let [entry (str class-name ".class")
                              ^bytes before (get-in @written [*compile-path* entry])]
                          (when (and before (not (java.util.Arrays/equals before content))) (swap! overwritten conj *compile-path*))
                          (swap! written assoc-in [*compile-path* entry] content))))
            left-as-source? (fn [n] (or (exactly n) (some #(or (= n %) (str/starts-with? n (str % "."))) under)))

            ;; What is known of each namespace that was loaded: the :dir of its classes,
            ;; or :shipped, if its JAR has them already, or :source, why it stays as source; and the
            ;; :needs, other namespaces, and :jars, those its classes were compiled against.
            known (atom {})
            directories (atom 0)
            current (ThreadLocal.)
            note (fn [n k v] (swap! known update-in [n k] (fnil conj #{}) v))
            needs (fn [n] (when-let [by (.get ^ThreadLocal current)] (when (not= n by) (note by :needs n))))
            ;; Whether a namespace has required another one, itself or by way of others.
            required? (fn [by n]
                        (loop [[at & more] [by], seen #{}]
                          (cond (nil? at) false
                                (= at n) true
                                (seen at) (recur more seen)
                                :else (recur (concat (:needs (@known at)) more) (conj seen at)))))
            at-start (into #{} (map (comp munged ns-name)) (all-ns))
            ;; The namespace whose code is being compiled where this is called from, by a macro say, and those that have
            ;; the functions which that calls. Those may keep the answer, and so give it to others that do not ask. None
            ;; for one that only runs what it has compiled: what that asks, it asks again as its classes are loaded.
            compiling (fn []
                        (let [by (.get ^ThreadLocal current)]
                          (when (and by (not (:shipped (@known by))))
                            (.walk (StackWalker/getInstance)
                                   (reify java.util.function.Function
                                     (apply [_ frames]
                                       (loop [frames (.iterator ^java.util.stream.Stream frames), inner nil, askers #{by}]
                                         (if (.hasNext ^java.util.Iterator frames)
                                           (let [^StackWalker$StackFrame frame (.next ^java.util.Iterator frames)
                                                 method (.getMethodName frame)
                                                 ;; The class of a function has the namespace before a `$`, and that of a record before a `.`.
                                                 caller (str/replace (.getClassName frame) #"\$.*" "")
                                                 caller (if (@known caller) caller (str/replace caller #"\.[^.]*$" ""))]
                                             (if (and (= method "compile1") (= (.getClassName frame) "clojure.lang.Compiler"))
                                               (when (not= inner "eval") askers)
                                               (recur frames method (if (and (@known caller) (not (at-start caller))) (conj askers caller) askers))))
                                           askers))))))))
            jar-of-class (fn [^Class c]
                           (some->> (some-> c .getProtectionDomain .getCodeSource .getLocation str)
                                    (re-find #"([^/]+\.jar)(?:!/)?$")
                                    second))
            ;; A macro can ask whether some class is there, and expand to one thing or another, and code can name
            ;; a class without an import. Here every library is there, but not for each test. So the JAR of any class
            ;; that is asked for while a namespace is compiled is one that its classes were compiled against, unless the
            ;; library always comes with it.
            ;; What the namespace being compiled has anyway is not held against a helper, though that may remember it:
            ;; core.async, for one, looks up classes for whoever uses `go`, and would be left as source.
            always-with? (fn [n jar] (let [own (:jar (@known n))] (or (= own jar) (contains? (comes-with own) jar))))
            application-loader (clojure.lang.RT/baseLoader)
            noting-loader (let [load-class (fn [^String class-name]
                                             (let [found (.loadClass ^ClassLoader application-loader class-name)]
                                               (when-let [jar (jar-of-class found)]
                                                 (when-let [by (.get ^ThreadLocal current)]
                                                   (when-not (always-with? by jar)
                                                     (doseq [n (compiling) :when (not (always-with? n jar))] (note n :jars jar)))))
                                               found))]
                            (proxy [ClassLoader] [application-loader]
                              (loadClass ([class-name] (load-class class-name)) ([class-name _] (load-class class-name)))))

            libs-in (fn libs-in [prefix spec]
                      (let [named #(munged (if prefix (str prefix "." %) %))]
                        (cond (symbol? spec) [(named spec)]
                              (and (sequential? spec) (symbol? (first spec)))
                              (if (or (nil? (second spec)) (keyword? (second spec)))
                                (when-not (some #{:as-alias} spec) [(named (first spec))])
                                (mapcat #(libs-in (first spec) %) (rest spec))))))

            ;; The namespace that a file is loaded for. A file without an `ns` form is part of the
            ;; one that loads it.
            declares-ns? (memoize (fn [^URL source]
                                    (try (with-open [reader (PushbackReader. (io/reader source))]
                                           (binding [*read-eval* false, *default-data-reader-fn* (fn [_ value] value)]
                                             (loop []
                                               (let [form (read {:read-cond :allow :features #{:clj} :eof nil} reader)]
                                                 (cond (nil? form) false
                                                       (and (seq? form) (= 'ns (first form))) true
                                                       :else (recur))))))
                                         (catch Throwable _ false))))
            shipped? (fn [n]
                       (when-let [classes (class-of n)]
                         (let [source (source-of n)]
                           (or (nil? source)
                               (> (clojure.lang.RT/lastModified classes (str (path-of n) "__init.class"))
                                  (clojure.lang.RT/lastModified source (str/replace (str source) #".*!/" "")))))))
            ;; Which of several is loaded is for the classpath of a test to say, and that is not this
            ;; one. In one JAR it is the `.clj` before the `.cljc`.
            unlike? (fn [n]
                      (let [all-of (fn [suffix] (enumeration-seq (.getResources (clojure.lang.RT/baseLoader) (str (path-of n) suffix))))
                            found (mapcat all-of [".clj" ".cljc"])
                            by-jar (map (comp first val) (group-by jar-of found))]
                        (and (next by-jar) (< 1 (count (distinct (map slurp by-jar)))))))

            ;; Clojure numbers functions, and the names that `gensym` makes, with one counter for all
            ;; namespaces. Here each namespace has a range of its own, which its name decides, so that
            ;; its classes are the same whatever was compiled before. Two that come to the same range
            ;; do not share it, for no two may make the same name: the second has the next that is free.
            ^java.util.concurrent.atomic.AtomicInteger counter
            (try (.get (doto (.getDeclaredField clojure.lang.RT "id") (.setAccessible true)) nil) (catch Throwable _ nil))
            range-size 10000
            ranges 200000
            first-of (fn [r] (* range-size (+ 1000 r)))
            taken (atom #{})
            take-range (fn [n]
                         (locking taken
                           (let [r (first (remove @taken (map #(mod (+ (hash n) %) ranges) (range ranges))))]
                             (swap! taken conj r)
                             r)))
            ;; One that makes more names than a range has goes on into those that follow. Whether they
            ;; were free.
            take-overrun (fn [r]
                           (locking taken
                             (let [more (range (inc r) (inc (quot (- (dec (.get counter)) (first-of 0)) range-size)))
                                   free? (not-any? @taken more)]
                               (swap! taken into more)
                               free?)))

            load-file-of clojure.core/load
            ;; A file can turn assertions off, and Clojure then leaves them off for whatever is loaded next.
            ;; What that is depends on the test. So here each namespace begins with them as they are at first, and a
            ;; test that has such a file on its classpath is given no classes.
            assertions? *assert*
            ;; How often one failed, and not which: where many require one that fails, each has to see it.
            failures (atom 0)
            ;; What was thrown -> the namespaces that it kept from loading.
            kept-from-loading (atom {})
            ;; Whether what was thrown says that there is no such namespace as one that failed before. When
            ;; that is required once more, Clojure may not load it again, and what comes next misses it.
            lacks-failed? (fn [^Throwable cause]
                            (let [[_ quoted plain] (re-matches #"namespace '(.+)' not found|No (?:such )?namespace: (\S+)(?: found)?"
                                                               (str (.getMessage cause)))
                                  other (or quoted plain)]
                              (boolean (and other (:cause (@known (munged other)))))))
            ;; Whether a namespace failed only for one that it needs, which what was thrown had kept from
            ;; loading before. Those that need each other in a circle are all at fault.
            fault-of-another? (fn [known n]
                                (let [threw (get @kept-from-loading (:cause (known n)) #{})
                                      needed (fn [n] (filter threw (:needs (known n))))
                                      leads-to-n? (fn [other]
                                                    (loop [[at & more] [other], seen #{}]
                                                      (cond (nil? at) false
                                                            (= at n) true
                                                            (seen at) (recur more seen)
                                                            :else (recur (concat (needed at) more) (conj seen at)))))]
                                  (boolean (some (complement leads-to-n?) (needed n)))))
            ;; A macro, an inlined function and a constant end up in what is compiled. So if a namespace gets another one from
            ;; elsewhere, whatever was compiled with either is right for some tests only. So too if it gets a function whose
            ;; class has the name of the one before, or a protocol with another interface. Any other function is looked up as the
            ;; code runs, and can be replaced.
            changed (atom #{})
            watch (fn [n]
                    (doseq [^clojure.lang.Var v (some-> (namespace-named (symbol (str/replace n "_" "-"))) ns-interns vals)
                            :when (and (var? v) (.hasRoot v))
                            :let [{:keys [macro inline const]} (meta v)
                                  protocol (fn [x] (when (map? x) (:on-interface x)))]
                            :when (or const (fn? (.getRawRoot v)) (protocol (.getRawRoot v)))]
                      (add-watch v ::changed
                                 (fn [_ _ before after]
                                   (let [by (.get ^ThreadLocal current)
                                         [old new] (map class [before after])]
                                     (when (and (not= by n)
                                                (cond const true
                                                      (protocol before) (not= (protocol before) (protocol after))
                                                      (= old new) false
                                                      :else (or macro inline
                                                                (= (some-> ^Class old .getName) (some-> ^Class new .getName)))))
                                       (swap! changed into (remove nil? [n by]))))))))
            load-one
            (fn [^String path n]
              (let [by (.get ^ThreadLocal current)
                    number (when counter (.get counter))
                    why (cond (left-as-source? n) "excluded"
                              (nil? (some-> (source-of n) jar-of)) "it is not in a JAR"
                              (unlike? n) "several JARs of the resolve have it, and they differ")
                    ;; Loaded once more, with `:reload`. Its code can be other code the second time, and classes are
                    ;; loaded only once, so that no classes do what the source does.
                    again? (some? (:dir (@known n)))
                    fresh? (nil? (namespace-named (symbol (str/replace n "_" "-"))))
                    dir (io/file scratch (str (swap! directories inc)))
                    loading (fn [compile?]
                              (let [r (when counter (take-range n))]
                                (when counter (.set counter (first-of r)))
                                (if compile?
                                  (do (.mkdirs dir) (binding [*compile-files* true *compile-path* (str dir)] (load-file-of path)))
                                  (binding [*compile-files* false] (load-file-of path)))
                                (when (and counter (not (take-overrun r)) compile?)
                                  (throw (Exception. "it makes so many names that some may be those of another namespace")))))]
                (needs n)
                (when (and by (not= *assert* assertions?)) (swap! known assoc-in [by :turns-assertions-off] true))
                (push-thread-bindings {#'*assert* assertions?})
                (when-not again? (swap! known assoc n {:order (count @known) :jar (some-> (source-of n) jar-of)}))
                (.set ^ThreadLocal current n)
                (try
                  (cond
                    again? (do (swap! known update n assoc :source "it is loaded more than once" :set-aside true) (loading false))
                    ;; Even with classes in its JAR, one to be left as source is no sure ground for others: first-party
                    ;; code may have another version of it.
                    (and (shipped? n) (not (left-as-source? n)))
                    (do (swap! known update n assoc :shipped true :jar (jar-of (class-of n))) (load-file-of path))
                    why (do (swap! known update n assoc :source why :set-aside true) (loading false))
                    :else
                    (let [failures-before @failures]
                      (try
                        (loading true)
                        (swap! known assoc-in [n :dir] dir)
                        (when (not= *assert* assertions?) (swap! known update n assoc :source "it turns assertions off" :set-aside true))
                        (catch Throwable thrown
                          (swap! known assoc-in [n :source] (root-message thrown))
                          ;; What needs a namespace that loads in no way does not load either.
                          (when (or (< failures-before @failures) (lacks-failed? (root-cause thrown))) (throw thrown))
                          (when fresh? (remove-ns (symbol (str/replace n "_" "-"))))
                          (loading false)))))
                  (watch n)
                  (catch Throwable thrown
                    (swap! failures inc)
                    (let [cause (root-cause thrown)]
                      (swap! known update n #(assoc % :source (or (:source %) (root-message thrown)) :cause cause))
                      (swap! kept-from-loading update cause (fnil conj #{}) n)
                      ;; Not a library that cannot be compiled, but one that lacks another: one that the
                      ;; resolve leaves out, a namespace that first-party code has, or one that failed, which
                      ;; is then the one to name.
                      (when (or (lacks-another? thrown) (lacks-failed? cause)) (swap! known assoc-in [n :set-aside] true)))
                    (throw thrown))
                  (finally
                    (when (not= *assert* assertions?) (swap! known assoc-in [n :turns-assertions-off] true))
                    (pop-thread-bindings)
                    (.set ^ThreadLocal current by)
                    (when counter (.set counter number))))))]

        (alter-var-root #'clojure.core/load
                        (fn [_]
                          (fn [& paths]
                            (doseq [^String path paths]
                              (let [here (#'clojure.core/root-directory (ns-name *ns*))
                                    full (subs (if (str/starts-with? path "/") path (str here "/" path)) 1)
                                    n (str/replace full "/" ".")
                                    source (source-of n)
                                    ;; Required by what it requires. Clojure throws, or does nothing if by itself.
                                    loading? (some #{(str "/" full)} @#'clojure.core/*pending-paths*)]
                                (if (and (not loading?) (if source (declares-ns? source) (class-of n)))
                                  (load-one path n)
                                  (load-file-of path)))))))
        ;; A namespace that is loaded already is not loaded again for the next that requires it.
        (doseq [v [#'clojure.core/require #'clojure.core/use]]
          (alter-var-root v (fn [f] (fn [& specs] (doseq [spec specs, n (libs-in nil spec)] (needs n)) (apply f specs)))))
        (alter-var-root #'clojure.core/requiring-resolve
                        (fn [f] (fn [sym] (when-let [n (namespace sym)] (needs (munged n))) (f sym))))
        ;; Whether a namespace is loaded, and has some var, depends on what a test loads first. So one that asks this
        ;; stays as source, unless it is of a namespace that it has itself required, or that is always there.
        (let [asks-for (fn [n]
                         (when (symbol? n)
                           (let [n (munged n), by (.get ^ThreadLocal current)]
                             (when (and by (not (at-start n)) (not (required? by n)) (or (source-of n) (class-of n)))
                               (doseq [asker (compiling) :when (not (required? asker n))]
                                 (swap! known update asker assoc :source (str "it asks whether " n " is loaded") :set-aside true))))))
              asks-for-var (fn [in sym]
                             (when-let [n (and (symbol? sym) (namespace sym))]
                               (asks-for (if-let [aliased (some-> (if (symbol? in) (namespace-named in) in) ns-aliases (get (symbol n)))]
                                           (ns-name aliased)
                                           (symbol n)))))
              before (fn [v asks] (alter-var-root v (fn [f] (fn [& args] (apply asks args) (apply f args)))))]
          (before #'clojure.core/ns-resolve (fn [in & more] (asks-for in) (asks-for-var in (last more))))
          (before #'clojure.core/resolve (fn [& more] (asks-for-var *ns* (last more))))
          (before #'clojure.core/find-var (fn [sym] (asks-for-var nil sym)))
          (doseq [v [#'clojure.core/find-ns #'clojure.core/the-ns #'clojure.core/ns-map #'clojure.core/ns-publics
                     #'clojure.core/ns-interns #'clojure.core/ns-aliases #'clojure.core/ns-refers #'clojure.core/ns-imports]]
            (before v asks-for))
          ;; Not `all-ns`: core.async goes through them all for each `go`, and none of it is in what that comes to.
          (before #'clojure.core/loaded-libs
                  (fn []
                    (doseq [asker (compiling)]
                      (swap! known update asker assoc :source "it asks which namespaces are loaded" :set-aside true)))))
        ;; `case` has the hash codes of its constants in what it compiles to. The hash code of a class, which a macro
        ;; can put there, is another one in each JVM, so that nothing would match.
        (let [same-in-each-jvm? (fn [x]
                                  (or (nil? x)
                                      (some #(instance? % x) [Number String Character Boolean clojure.lang.Named java.util.Date java.util.UUID])))]
          (alter-var-root #'clojure.core/case
                          (fn [f]
                            (fn [form env value & clauses]
                              (when-let [by (.get ^ThreadLocal current)]
                                (let [constants (take-nth 2 (if (odd? (count clauses)) (butlast clauses) clauses))]
                                  (when-not (every? same-in-each-jvm? (remove coll? (mapcat #(tree-seq coll? seq %) constants)))
                                    (swap! known update by assoc :source "it has a `case` whose constants differ from JVM to JVM" :set-aside true))))
                              (apply f form env value clauses)))))

        (.setContextClassLoader (Thread/currentThread) noting-loader)
        (let [printed (java.io.StringWriter.)]
          (binding [*out* printed *err* printed]
            (doseq [n wanted :when (or (source-of (munged n)) (class-of (munged n)))]
              (with-bindings {#'*assert* assertions?, clojure.lang.Compiler/LOADER noting-loader}
                (try (require n) (catch Throwable _))
                ;; A library can set another, or none.
                (.setContextClassLoader (Thread/currentThread) noting-loader)))))
        (.setContextClassLoader (Thread/currentThread) application-loader)

        ;; What a namespace refers to without having asked for it: names it was given by a macro,
        ;; and the JARs of the Java classes it imports.
        (doseq [[n _] @known, :let [found (namespace-named (symbol (str/replace n "_" "-")))] :when found]
          (doseq [other (concat (vals (ns-aliases found)) (map #(.ns ^clojure.lang.Var %) (filter var? (vals (ns-refers found)))))
                  :let [other (munged (ns-name other))] :when (not= other n)]
            (note n :needs other))
          (doseq [c (vals (ns-imports found)) :let [jar (jar-of-class c)] :when jar]
            (note n :jars jar)))

        ;; The class of a `defn` is named by its namespace and its name alone. So there are two of one name where a file
        ;; defines a function a second time, or changes one of another namespace, and only one of them can be in a JAR.
        ;; Both namespaces then stay as source, with all that needs them: some of that may have been compiled with what
        ;; was changed, and a test need not have what changed it.
        (let [namespace? (memoize (fn [n] (or (@known n) (source-of n) (class-of n))))
              ;; `a/b$f.class` is of the namespace `a.b`, or else of a type `b` in the namespace `a`.
              owner-of (fn [entry]
                         (let [named (str/replace (re-find #"^[^$]*?(?=\$|__init\.class$|\.class$)" entry) "/" ".")]
                           (if (namespace? named) named (str/replace named #"\.[^.]*$" ""))))
              made-by (reduce (fn [made-by [n entry]] (update made-by entry (fnil conj #{}) n))
                              {}
                              (for [[n {:keys [dir]}] @known :when dir, entry (keys (@written (str dir)))] [n entry]))
              ;; Whether a JAR has the class already, other than that of the one namespace that made it here.
              there? (fn [entry owner by]
                       (when-let [there (io/resource entry)]
                         (or (:shipped (@known owner)) (not= (jar-of there) (:jar (@known (first by)))))))
              twice (concat (filter @known @changed)
                            (for [[n {:keys [dir]}] @known :when (and dir (@overwritten (str dir)))] n)
                            (for [[entry by] made-by
                                  :let [owner (owner-of entry)]
                                  :when (and (some #(not= owner %) by) (or (next by) (there? entry owner by)))
                                  n (conj by owner) :when (@known n)]
                              n))]
          ;; A record or type that a library defines is there only when that has been loaded. So a namespace that has
          ;; found one, and has not required the namespace that defines it, stays as source.
          (doseq [[n {:keys [dir source]}] @known :when (and dir (not source))
                  :let [makers (fn [class-name] (made-by (str (str/replace class-name "." "/") ".class")))
                        foreign? (fn [class-name] (when-let [by (makers class-name)] (not (by n))))]]
            (try
              (let [used (into #{} (mapcat (fn [[_ content]] (classes-used content foreign?))) (@written (str dir)))]
                (when-let [other (some (fn [by] (when-not (some #(required? n %) by) (first by))) (map makers used))]
                  (swap! known update n assoc :source (str "it uses a class of " other ", which it does not require") :set-aside true)))
              ;; Only this one is in doubt then, and not all of them.
              (catch Exception thrown (swap! known assoc-in [n :source] (str "its classes cannot be read: " (root-message thrown))))))
          ;; Not one that stays for another reason: that may be one to warn of.
          (doseq [n twice :when (not (:source (@known n)))]
            (swap! known update n assoc :source "it has something that is defined twice" :set-aside true)))

        (let [known @known
              loaded (into #{} (map munged) (loaded-libs))
              stays-source? (fn [n]
                              (if-let [{:keys [source]} (known n)]
                                source
                                ;; Clojure loads its own specs, from source, as it starts, in every
                                ;; JVM. They hold no protocol, record or type to miss.
                                (when (and (loaded n) (not= n "clojure.core.specs.alpha") (source-of n) (not (shipped? n)))
                                  "it was loaded, by a `user.clj` say, before libraries were compiled")))
              kept (surviving (into {} (map (fn [[n {:keys [needs]}]] [n (or needs #{})])) known) stays-source?)
              lost? (fn [n] (or (stays-source? n) (and (known n) (not (kept n)))))
              needs-lost (fn [n] (when (lost? n) (some #(when (lost? %) (str "it needs " %)) (sort (:needs (known n))))))
              jar-of-ns (fn [n] (or (:jar (known n)) (some-> (or (class-of n) (source-of n)) jar-of)))
              ;; These are not from Clojure's compiler: a library can write classes of its own.
              files-in (fn [^File dir]
                         (for [^File f (file-seq dir) :when (.isFile f)]
                           [(str/replace (str (.relativize (.toPath dir) (.toPath f))) "\\" "/")
                            (java.nio.file.Files/readAllBytes (.toPath f))]))
              classes (into (sorted-map)
                            (for [[n {:keys [dir]}] known :when (and dir (kept n))]
                              [n (into (sorted-map)
                                       (for [[entry content] (into (@written (str dir) {}) (files-in dir))]
                                         [entry (if (str/includes? entry "/proxy$") (in-order content) content)]))]))]
          (write-jar (io/file out-dir "classes.jar") (apply merge {} (vals classes)))
          (spit (io/file out-dir "compiled.edn")
                (pr-str {:compiled (into (sorted-map)
                                         (for [[n files] classes :let [{:keys [order jar needs jars]} (known n)]]
                                           [n {:order order
                                               :jar jar
                                               :needs (into (sorted-set) (filter classes) needs)
                                               :jars (disj (into (sorted-set) (remove nil?) (concat jars (map jar-of-ns needs))) jar)
                                               :classes (vec (keys files))}]))
                         :failed (into (sorted-map)
                                       (for [[n {:keys [source set-aside]}] known
                                             :when (and source (not set-aside) (not (fault-of-another? known n)))]
                                         [n source]))
                         :assertions-off (into (sorted-set) (keep :jar) (filter :turns-assertions-off (vals known)))
                         ;; Every one that was not compiled, those that are not at fault as well.
                         :not-compiled (into (sorted-map)
                                             (for [n (into (set (keys known)) (mapcat :needs) (vals known))
                                                   :let [why (or (stays-source? n) (needs-lost n))]
                                                   :when why]
                                               [n why]))}))))

      ;; in-dir: what "compile" left, with its classes.jar first on the classpath. out-dir/jars has
      ;; the classes of each JAR in a JAR of the same name; out-dir/precompiled.json says which other
      ;; JARs each needs, and which namespaces had to stay as source.
      "check"
      (let [context-loader (.getContextClassLoader (Thread/currentThread))
            {:keys [compiled failed not-compiled assertions-off]} (read-string (slurp (io/file in-dir "compiled.edn")))
            printed (java.io.StringWriter.)
            broken (binding [*out* printed *err* printed]
                     (into (sorted-map)
                           ;; In the order in which they were compiled: some load only after another.
                           (for [n (sort-by (comp :order compiled) (keys compiled))
                                 :let [_ (.setContextClassLoader (Thread/currentThread) context-loader)
                                       problem (try (require (symbol (str/replace n "_" "-")))
                                                    nil
                                                    (catch Throwable thrown (root-message thrown)))]
                                 :when problem]
                             [n problem])))
            _ (.setContextClassLoader (Thread/currentThread) context-loader)
            kept (surviving (into {} (map (fn [[n {:keys [needs]}]] [n needs])) compiled) broken)
            ;; Of those that broke, the ones to name are those that need no other that did.
            roots (into (sorted-map) (remove (fn [[n _]] (some broken (:needs (compiled n))))) broken)
            by-jar (group-by (comp :jar compiled) (sort kept))
            json (fn json [value]
                   (cond (map? value) (str "{" (str/join "," (map (fn [[k v]] (str (json k) ":" (json v))) value)) "}")
                         (coll? value) (str "[" (str/join "," (map json value)) "]")
                         (number? value) (str value)
                         :else (let [text (str/replace (str value) #"\p{Cntrl}+" " ")]
                                 (str "\"" (str/replace text #"[\\\"]" #(str "\\" %)) "\""))))]
        (with-open [jar (JarFile. (io/file in-dir "classes.jar"))]
          (doseq [[name namespaces] by-jar]
            (write-jar (io/file out-dir "jars" name)
                       (for [n namespaces, entry (:classes (compiled n))]
                         [entry (.readAllBytes (.getInputStream jar (.getEntry jar entry)))]))))
        (spit (io/file out-dir "precompiled.json")
              (json (sorted-map "namespaces" (count kept)
                                "jars" (into (sorted-map) (for [[name namespaces] by-jar]
                                                            [name (disj (into (sorted-set) (mapcat #(:jars (compiled %))) namespaces)
                                                                        name)]))
                                "assertions_off" assertions-off
                                "failed" (merge failed roots)
                                "from_source" (into not-compiled
                                                    (for [n (keys compiled)
                                                          :when (not (kept n))
                                                          :let [lost (first (remove kept (:needs (compiled n))))]]
                                                      [n (or (broken n) (str "it needs " lost))])))))))
    (flush)
    (System/exit 0)
    (catch Throwable thrown
      (binding [*out* *err*]
        (println (root-message thrown))
        (doseq [frame (take 15 (.getStackTrace ^Throwable (root-cause thrown)))] (println "  at" (str frame)))
        (flush))
      (System/exit 1))))
