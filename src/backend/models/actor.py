from dataclasses import dataclass
from typing import Optional

from .enums import Role


@dataclass(frozen=True)
class Actor:
    user_id: int
    role: Role
    clinic_id: Optional[int] = None

    @classmethod
    def of(cls, user_id, role, clinic_id=None):
        return cls(int(user_id), role if isinstance(role, Role) else Role(role), clinic_id)

    def has_role(self, *roles):
        return self.role in roles

    @property
    def is_patient(self):
        return self.role == Role.PATIENT

    @property
    def is_doctor(self):
        return self.role == Role.DOCTOR

    @property
    def is_clinic_admin(self):
        return self.role == Role.CLINIC_ADMIN

    @property
    def is_support(self):
        return self.role == Role.SUPPORT
