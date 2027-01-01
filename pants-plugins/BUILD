PLUGIN_VERSION = "0.4.0"

# The lockfiles of the JVM tools that the plugin runs. They are read as resources of the package
# (`importlib.resources`), so the sources depend on them: that is what puts them beside the code
# in a test's sandbox and in the wheel.
resources(
    name="tool-lockfiles",
    sources=["pants_backend_clojure/subsystems/*.lock"],
)

# The Clojure code that the plugin runs, which it reads the same way.
resources(
    name="scripts",
    sources=["pants_backend_clojure/scripts/**/*.clj"],
)

# The same files once more, so that `pants lint` and `pants fmt` see them. `pants check` would run
# them. They have a resolve of their own, because all Clojure code of a resolve is seen together:
# in that of the examples, the scripts would be in the paths of their `deps.edn` and in their REPL.
clojure_sources(
    name="scripts-to-lint",
    sources=["pants_backend_clojure/scripts/**/*.clj"],
    resolve="plugin-scripts",
    skip_clojure_check=True,
)

python_sources(
    name="pants-plugin-sources",
    sources=["pants_backend_clojure/**/*.py"],
    dependencies=[":scripts", ":tool-lockfiles"],
    **parametrize("pants-2.33", resolve="pants-2.33"),
    **parametrize("pants-2.34", resolve="pants-2.34"),
)

python_sources(
    name="test-fixtures",
    sources=["tests/**/*_fixtures.py"],
    **parametrize("pants-2.33", resolve="pants-2.33"),
    **parametrize("pants-2.34", resolve="pants-2.34"),
)

python_tests(
    name="test-plugin-sources",
    sources=["tests/**/test_*.py"],
    # The slowest file takes five to ten minutes in CI: split one that gets near the limit. A test
    # that hangs (a JVM that never exits, a download that never ends) is stopped instead of holding CI.
    timeout=900,
    **parametrize("pants-2.33", resolve="pants-2.33"),
    **parametrize("pants-2.34", resolve="pants-2.34"),
)

# The !! (strong exclude) dependencies below prevent pantsbuild.pants and
# pantsbuild.pants.testutil from appearing in the wheel's install_requires.
# Pants supplies these at runtime from its own venv, so they must not be
# declared as dependencies of the published plugin.
python_distribution(
    name="wheel",
    dependencies=[
        ":pants-plugin-sources@parametrize=pants-2.33",
        # At the root of what setuptools builds from, where it looks for a licence file.
        "//:license",
        "!!3rdparty/python:pants-2.33#pantsbuild.pants",
        "!!3rdparty/python:pants-2.33#pantsbuild.pants.testutil",
    ],
    provides=setup_py(
        name="pants-backend-clojure",
        version=PLUGIN_VERSION,
        description="A Clojure backend for the Pants build system",
        author="Stephen Hopper",
        author_email="stephenmhopper@gmail.com",
        url="https://github.com/enragedginger/pants_backend_clojure",
        license="Apache-2.0",
        python_requires=">=3.14",
        classifiers=[
            "Development Status :: 4 - Beta",
            "Intended Audience :: Developers",
            "License :: OSI Approved :: Apache Software License",
            "Programming Language :: Python :: 3",
            "Programming Language :: Python :: 3.14",
            "Topic :: Software Development :: Build Tools",
        ],
        keywords=["pantsbuild", "pants", "clojure", "jvm", "build-system"],
        long_description_content_type="text/markdown",
    ),
    long_description_path="README.md",
    wheel=True,
    sdist=True,
)
