"""Doctor search endpoints (UC-07, screen S2). Public: guests and patients.
Profile/slots endpoints (UC-08, UC-09) live in Mai's DoctorController."""
from flask import Blueprint, jsonify, request

from src.backend.services.doctor_directory_service import DoctorDirectoryService

doctor_search_bp = Blueprint("doctor_search", __name__, url_prefix="/api/v1/doctors")


class DoctorSearchController:
    def __init__(self):
        self._service = None

    @property
    def service(self):
        if self._service is None:
            self._service = DoctorDirectoryService()
        return self._service

    def search(self):
        criteria = {k: request.args.get(k) for k in
                    ("specialty_id", "clinic_id", "q", "date", "page", "page_size")}
        return jsonify(self.service.search_doctors(criteria)), 200

    def filters(self):
        return jsonify(self.service.get_search_filters()), 200


_c = DoctorSearchController()


@doctor_search_bp.get("")
def search():
    return _c.search()


@doctor_search_bp.get("/filters")
def filters():
    return _c.filters()
