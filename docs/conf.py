# sphinx configuration
from importlib.metadata import version as get_version

project = "plone.app.event"
copyright = "2012, Plone Foundation"

extensions = [
    "sphinx.ext.doctest",
    "sphinx.ext.coverage",
    "sphinx.ext.autodoc",
    "sphinx.ext.viewcode",
    "sphinx.ext.autosummary",
]
master_doc = "index"

language = "en"
html_theme = "sphinx_rtd_theme"

version = release = get_version(project)
