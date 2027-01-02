;; Runs the tests of one namespace, writes a JUnit XML report of them, and exits 0 if they all pass.
;;
;; Its arguments are `run`, the namespace, the path of the report, the path of a file to write when all tests have
;; passed and, unless the file is allowed to run no tests, what to say if it runs none. For a file that has no
;; namespace the first is `no-namespace`, and the second a name for the report. Nothing is loaded then, and the last is
;; what is wrong.
;;
;; What the run prints is what clojure.test prints, by its own `report` methods, untouched. The
;; script puts a method of its own in front of four of them (a test beginning, a test ending, a
;; failure, an error), which notes the event and then calls the one that was there. `report`
;; stays the multimethod it is, so an event of any other type, and a method that a library adds
;; for one, are dispatched as ever.
;;
;; The report is written by the script and not by `clojure.test.junit`, which leaves a file that
;; is not XML when a fixture throws, when the namespace does not load, and when a value holds a
;; character XML has no place for, and which counts and times nothing. Here the first two are a
;; test case of their own that failed, so that a report never says that nothing failed when
;; something did; and the exception is then thrown on, to be printed and exited on as before.

;; It runs in `user`, as code that it loads may expect.
(require 'clojure.test 'clojure.stacktrace 'clojure.string 'clojure.java.io)

(let [[kind ns-name report-path finished-path no-tests-message] *command-line-args*
      test-ns (symbol ns-name)
      report clojure.test/report
      ;; :cases are the tests that have ended. :running are those that have not, the innermost
      ;; last: a test may call another. :loose is what was reported outside any test.
      run (atom {:cases [] :running [] :loose []})
      phase (volatile! "loading the namespace")
      begun (System/nanoTime)

      brief (fn [text] (if (< 300 (count text)) (str (subs text 0 300) "...") text))
      problem (fn [event text]
                (let [actual (:actual event)
                      thrown (when (instance? Throwable actual) actual)]
                  {:tag (if (= :fail (:type event)) "failure" "error")
                   :type (when thrown (.getName (class thrown)))
                   :message (brief (cond
                                     thrown (or (.getMessage ^Throwable thrown) (.getName (class thrown)))
                                     (:message event) (str (:message event))
                                     :else (binding [*print-length* 20 *print-level* 5] (pr-str actual))))
                   :text (clojure.string/triml text)}))
      ;; The test that an event belongs to is the one clojure.test names for it, which is also
      ;; what it prints; failing that, the innermost.
      of-var (fn [running var] (or (last (filter #(= var (:var %)) running)) (peek running)))
      note (fn [problem]
             (let [var (first clojure.test/*testing-vars*)]
               (swap! run (fn [{:keys [running] :as so-far}]
                            (if-let [case (of-var running var)]
                              (assoc so-far :running (mapv #(if (identical? case %) (update % :problems conj problem) %) running))
                              (update so-far :loose conj problem))))))
      end-case (fn [{:keys [running] :as so-far} var]
                 (if-let [case (of-var running var)]
                   (-> so-far
                       (assoc :running (vec (remove #(identical? case %) running)))
                       (update :cases conj {:name (:name case)
                                            :nanos (- (System/nanoTime) (:begun case))
                                            :problems (:problems case)}))
                   so-far))
      watch (fn [type around]
              (let [stock (or (get-method report type) (get-method report :default))]
                (.addMethod ^clojure.lang.MultiFn report type (fn [event] (around stock event)))))
      watch-the-run (fn []
                      (watch :begin-test-var
                             (fn [stock event]
                               (swap! run update :running conj
                                      {:var (:var event)
                                       :name (str (:name (meta (:var event))))
                                       :begun (System/nanoTime)
                                       :problems []})
                               (stock event)))
                      (watch :end-test-var
                             (fn [stock event]
                               (try (stock event) (finally (swap! run end-case (:var event))))))
                      (doseq [type [:fail :error]]
                        (watch type
                               (fn [stock event]
                                 ;; What is printed for the event is caught, handed on to where it
                                 ;; was going, and kept for the report.
                                 (let [out clojure.test/*test-out*
                                       text (java.io.StringWriter.)]
                                   (try
                                     (binding [clojure.test/*test-out* text] (stock event))
                                     (finally
                                       (.write ^java.io.Writer out (str text))
                                       (.flush ^java.io.Writer out)
                                       (note (problem event (str text))))))))))

      crashed (fn [^Throwable thrown]
                (let [cause (clojure.stacktrace/root-cause thrown)
                      crash {:tag "error"
                             :type (.getName (class cause))
                             :message (brief (or (.getMessage ^Throwable cause) (.getName (class cause))))
                             :text (with-out-str (clojure.stacktrace/print-cause-trace thrown))}]
                  (swap! run (fn [so-far]
                               (if (seq (:running so-far))
                                 (loop [so-far (update so-far :running (fn [running] (mapv #(update % :problems conj crash) running)))]
                                   (if (seq (:running so-far)) (recur (end-case so-far nil)) so-far))
                                 (update so-far :cases conj {:name (str "(" @phase ")") :nanos 0 :problems [crash]}))))))

      ;; XML 1.0 has no way to hold most control characters, escaped or not.
      sound (fn [text]
              (let [builder (StringBuilder.)]
                (doseq [point (.toArray (.codePoints (str text)))]
                  (.appendCodePoint builder
                                    (int (if (or (= 9 point) (= 10 point) (= 13 point)
                                                 (<= 0x20 point 0xD7FF) (<= 0xE000 point 0xFFFD) (<= 0x10000 point 0x10FFFF))
                                           point
                                           0xFFFD))))
                (str builder)))
      in-text (fn [text]
                (-> (sound text)
                    (clojure.string/replace "&" "&amp;")
                    (clojure.string/replace "<" "&lt;")
                    (clojure.string/replace ">" "&gt;")
                    (clojure.string/replace "\r" "&#13;")))
      in-attribute (fn [text]
                     (-> (in-text text)
                         (clojure.string/replace "\"" "&quot;")
                         (clojure.string/replace "\n" "&#10;")
                         (clojure.string/replace "\t" "&#9;")))
      seconds (fn [nanos] (String/format java.util.Locale/ROOT "%.3f" (object-array [(/ nanos 1e9)])))
      has (fn [tag case] (some #(= tag (:tag %)) (:problems case)))
      xml (fn []
            (let [{:keys [cases loose]} @run
                  cases (cond-> cases (seq loose) (conj {:name "(outside any test)" :nanos 0 :problems loose}))]
              (str "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
                   "<testsuite name=\"" (in-attribute ns-name) "\""
                   " tests=\"" (count cases) "\""
                   " failures=\"" (count (filter #(and (has "failure" %) (not (has "error" %))) cases)) "\""
                   " errors=\"" (count (filter #(has "error" %) cases)) "\""
                   " time=\"" (seconds (- (System/nanoTime) begun)) "\">\n"
                   (apply str
                          (for [{:keys [name nanos problems]} cases]
                            (str "  <testcase name=\"" (in-attribute name) "\" classname=\"" (in-attribute ns-name) "\""
                                 " time=\"" (seconds nanos) "\""
                                 (if (empty? problems)
                                   "/>\n"
                                   (str ">\n"
                                        (apply str
                                               (for [{:keys [tag type message text]} problems]
                                                 (str "    <" tag " message=\"" (in-attribute message) "\""
                                                      (when type (str " type=\"" (in-attribute type) "\""))
                                                      ">" (in-text text) "</" tag ">\n")))
                                        "  </testcase>\n")))))
                   "</testsuite>\n")))

      ;; Test code can take a method of `report` away again while the tests run, by defining
      ;; its own for failures, or bind `report` to something else. What is reported then is
      ;; counted by clojure.test and printed, and not seen here. The report says so, as a test
      ;; case that failed: it must not say that all is well.
      unseen (fn [counted]
               (let [problems (mapcat :problems (conj (:cases @run) {:problems (:loose @run)}))
                     seen (fn [tag] (count (filter #(= tag (:tag %)) problems)))
                     missing (+ (max 0 (- (:fail counted 0) (seen "failure"))) (max 0 (- (:error counted 0) (seen "error"))))]
                 (when (pos? missing)
                   (let [text (str missing " failed assertion(s) or error(s) were reported by clojure.test in a way that this"
                                   " report has no record of. What the tests printed has them.")]
                     (swap! run update :cases conj
                            {:name "(not recorded in this report)" :nanos 0 :problems [{:tag "error" :message text :text text}]})))))

      outcome (try
                (if (= kind "no-namespace")
                  {}
                  (do
                    (require test-ns)
                    (vreset! phase "running the tests")
                    (watch-the-run)
                    (clojure.test/run-tests test-ns)))
                (catch Throwable thrown
                  (try (crashed thrown) (catch Throwable _))
                  thrown))
      ;; No test ran and nothing was asserted, in a file that is not allowed that: a failure,
      ;; with the message that the runner was given to say so.
      nothing-ran (and (map? outcome)
                       (some? no-tests-message)
                       (every? #(zero? (get outcome % 0)) [:test :pass :fail :error]))]
  (when nothing-ran
    (swap! run update :cases conj
           {:name (if (= kind "no-namespace") "(finding the namespace)" "(no tests)")
            :nanos 0
            :problems [{:tag "error" :message (brief (first (clojure.string/split-lines no-tests-message))) :text no-tests-message}]})
    (binding [*out* *err*]
      (print no-tests-message)
      (flush)))
  ;; A report that cannot be written is no reason for the tests to have another outcome.
  (try
    (when (map? outcome) (unseen outcome))
    (clojure.java.io/make-parents report-path)
    (spit report-path (xml) :encoding "UTF-8")
    (catch Throwable thrown
      (try (.delete (clojure.java.io/file report-path)) (catch Throwable _))
      (binding [*out* *err*]
        (println "The test report could not be written to" report-path "-" (str thrown)))))
  (when (instance? Throwable outcome) (throw outcome))
  (if (and (clojure.test/successful? outcome) (not nothing-ran))
    (do
      ;; Code under test can end the JVM before this, and with the exit code 0. Without this file, that is a failure.
      ;; It can also have replaced `spit`.
      (.createNewFile (java.io.File. ^String finished-path))
      (System/exit 0))
    (System/exit 1)))
