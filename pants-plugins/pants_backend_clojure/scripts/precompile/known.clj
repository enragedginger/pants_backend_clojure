;; What is known of each namespace that was loaded.

(ns precompile.known
  (:require [precompile.shared :refer [jar-of reaches? source-of]]))

(def known
  "By the name of the namespace:
  :order          how many were loaded before it
  :jar            the JAR it is in
  :needs          the other namespaces that it needs
  :jars           the JARs that its classes were compiled against, besides those of :needs
  :dir            the directory of its classes, if it was compiled
  :shipped        true if its JAR has its classes already
  :source         why it stays as source, if it does
  :expected       true if that is nothing to warn of
  :failed         true if it does not load, from source either
  :assertions-off true if it turns assertions off"
  (atom {}))

(def ^:private ^ThreadLocal current (ThreadLocal.))

(defn being-loaded
  "The namespace that this thread is loading, if any."
  []
  (.get current))

(defn with-being-loaded [n f]
  (let [before (being-loaded)]
    (.set current n)
    (try (f) (finally (.set current before)))))

(defn set-known! [n k v] (swap! known assoc-in [n k] v))

(defn note! [n k v] (swap! known update-in [n k] (fnil conj #{}) v))

(defn add-namespace! [n]
  (swap! known assoc n {:order (count @known) :jar (some-> (source-of n) jar-of)}))

(defn leave-as-source!
  "For a reason that is nothing to warn of."
  [n why]
  (swap! known update n assoc :source why :expected true))

(defn need!
  "The namespace that is being loaded needs `n`."
  [n]
  (when-let [by (being-loaded)]
    (when (not= n by) (note! by :needs n))))

(defn required?
  "Whether a namespace has required another one, itself or by way of others."
  [by n]
  (reaches? #(:needs (@known %)) by n))
