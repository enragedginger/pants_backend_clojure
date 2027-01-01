;; Clojure numbers functions, and the names that `gensym` makes, with one counter for all namespaces. Here each
;; namespace has a range of its own, which its name decides, so that its classes are the same whatever was compiled
;; before. Two that come to the same range do not share it, for no two may make the same name: the second has the next
;; that is free.

(ns precompile.names
  (:import (java.util.concurrent.atomic AtomicInteger)))

(def ^:private ^AtomicInteger counter
  (try (.get (doto (.getDeclaredField clojure.lang.RT "id") (.setAccessible true)) nil)
       (catch Throwable _ nil)))

(def ^:private range-size 10000)
(def ^:private ranges 200000)
(def ^:private taken (atom #{}))

(defn- start-of [r] (* range-size (+ 1000 r)))

(defn- take-range! [n]
  (locking taken
    (let [r (first (remove @taken (map #(mod (+ (hash n) %) ranges) (range ranges))))]
      (swap! taken conj r)
      r)))

(defn- take-overrun!
  "Takes the ranges after `r` that were used as well, for more names than a range has. Returns whether they were free."
  [r]
  (locking taken
    (let [more (range (inc r) (inc (quot (- (dec (.get counter)) (start-of 0)) range-size)))
          free? (not-any? @taken more)]
      (swap! taken into more)
      free?)))

(defn with-own-names
  "Calls `f`, which makes names for the namespace `n`. Returns whether none of them can be those of another."
  [n f]
  (if counter
    (let [before (.get counter)
          r (take-range! n)]
      (.set counter (start-of r))
      (try (f)
           (take-overrun! r)
           (finally (.set counter before))))
    (do (f) true)))
