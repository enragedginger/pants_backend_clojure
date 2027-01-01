;; Reading Clojure source files, as far as the build has to know what they say.

(ns deploy-jar.source
  (:require [clojure.java.io :as io]
            [clojure.string :as str]))

(def lenient-resolver
  "Reads `::alias/name` and the like without knowing the file's aliases."
  (reify clojure.lang.LispReader$Resolver
    (currentNS [_] 'user)
    (resolveClass [_ sym] sym)
    (resolveAlias [_ sym] sym)
    (resolveVar [_ sym] sym)))

(defn read-all-forms
  "The top-level forms of a source file as Clojure reads them, up to the first it cannot read,
  and whether that was all of them."
  [file]
  (with-open [reader (java.io.PushbackReader. (io/reader file))]
    (binding [*default-data-reader-fn* (fn [_ value] value)
              *reader-resolver* lenient-resolver
              *read-eval* false]
      (let [end (Object.)
            unreadable (Object.)]
        (loop [forms []]
          (let [form (try
                       (read {:read-cond :allow :features #{:clj} :eof end} reader)
                       (catch Exception _ unreadable))]
            (cond
              (identical? end form) [forms true]
              (identical? unreadable form) [forms false]
              :else (recur (conj forms form)))))))))

(defn options-map
  "The options of a gen-class as gen-class takes them: in pairs, a later one replacing an earlier."
  [options]
  (into {} (map vec (partition 2 options))))

(defn- ns-form [forms]
  (first (filter #(and (seq? %) (= 'ns (first %))) forms)))

(defn declared-namespace
  "The name in the `ns` form, or nil."
  [forms]
  (let [ns-name (second (ns-form forms))]
    (when (symbol? ns-name) ns-name)))

(defn gen-classes
  "The classes that the forms of a source file generate, each as its options with gen-class's
  defaults filled in: the ns form's :gen-class clause first, then top-level gen-class forms.
  :stated holds the options that were written out."
  [forms]
  (let [ns-name (declared-namespace forms)
        ;; ns takes the first :gen-class clause and gives it these defaults.
        clause (first (filter #(and (seq? %) (= :gen-class (first %))) (rest (ns-form forms))))
        from-ns (when (and ns-name clause)
                  (let [options (options-map (rest clause))]
                    [(merge {:name (symbol (str/replace (str ns-name) "-" "_")) :impl-ns ns-name :main true :prefix "-"}
                            options
                            {:stated (set (keys options)) :in-ns-form true})]))
        from-body (for [form forms
                        :when (and (seq? form) (contains? #{'gen-class 'clojure.core/gen-class} (first form)))
                        :let [options (options-map (rest form))]
                        :when (:name options)]
                    ;; Outside ns, gen-class looks for the functions in the current namespace
                    ;; unless told otherwise, and makes no main method unless asked.
                    (merge {:impl-ns (or ns-name (:name options)) :main false :prefix "-"}
                           options
                           {:stated (set (keys options)) :in-ns-form false}))]
    (concat from-ns from-body)))

(defn generated-classes
  "The names of the classes and interfaces that the forms of a source file generate."
  [forms]
  (concat (map :name (gen-classes forms))
          (for [form forms
                :when (and (seq? form) (contains? #{'gen-interface 'clojure.core/gen-interface} (first form)))
                :let [{class-name :name} (options-map (rest form))]
                :when class-name]
            class-name)))

(defn mentions?
  "Whether the symbol occurs in the forms, anywhere but inside a (comment ...)."
  [forms sym]
  (let [inside? (fn [form] (and (coll? form) (not (and (seq? form) (= 'comment (first form))))))]
    (boolean (some #(= sym %) (tree-seq inside? seq forms)))))
