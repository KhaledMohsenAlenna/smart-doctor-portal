"""Shared Flask extensions.
NOTE for integration: if the team leader's create_app() already defines `db`,
keep ONE `db` object in the project and point these imports to it.
"""
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
