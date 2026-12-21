"""Controller layer (the C of MVC), split into domain-based Flask Blueprint packages.

    auth/        login, register, logout, e-mail verification, password reset, profile
    patient/     doctor search, booking, assistant chat (RAG), assistant actions, voice
    doctor/      schedule, working hours, slots, time off, doctor copilot
    admin/       catalog, knowledge base, users, policy, exceptions, reports, operations, copilot
    operations/  audit log, notification delivery, contact-admin tickets
    common/      shared helpers (no blueprints)

Every module defines its Blueprint objects; discover_blueprints() finds them so app.create_app() registers each
package without a hand-written list. Controllers only parse the request, call a service and pick a view.
"""
import importlib
import pkgutil

from flask import Blueprint

DOMAIN_PACKAGES = ("auth", "patient", "doctor", "admin", "operations")


def discover_blueprints():
    """[(package, blueprint)] of every domain package, in a stable order."""
    found = []
    for package_name in DOMAIN_PACKAGES:
        package = importlib.import_module(f"{__name__}.{package_name}")
        for module_info in sorted(pkgutil.iter_modules(package.__path__), key=lambda info: info.name):
            module = importlib.import_module(f"{package.__name__}.{module_info.name}")
            for value in vars(module).values():
                if isinstance(value, Blueprint) and value.import_name == module.__name__:
                    found.append((package_name, value))
    return found
