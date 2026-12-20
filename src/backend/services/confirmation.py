"""Two-step confirmation for every Phase 5 write action (no silent mutations).

Step 1 (no write): the service builds a preview and the controller shows it with a signed token.
Step 2: the write runs only when the token is valid for the same user, action and target, and is
not older than MAX_AGE_SECONDS. The parameters of the action travel inside the signed token, so
they cannot be changed between the preview and the write.
"""
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from ..models.exceptions import ConflictException, ForbiddenException

MAX_AGE_SECONDS = 600
SALT = "phase5-confirmation"


class ConfirmationGate:
    def __init__(self, secret_key, max_age=MAX_AGE_SECONDS):
        self._serializer = URLSafeTimedSerializer(secret_key, salt=SALT)
        self._max_age = max_age

    def issue(self, actor, action, target, payload=None):
        return self._serializer.dumps({"u": actor.user_id, "a": action, "t": str(target), "p": payload or {}})

    def verify(self, token, actor, action, target):
        """Returns the signed payload, or raises when the token is missing, forged, expired or for something else."""
        if not token:
            raise ForbiddenException("This action needs confirmation first.")
        try:
            data = self._serializer.loads(token, max_age=self._max_age)
        except SignatureExpired:
            raise ConflictException("The confirmation expired. Review the action again.")
        except BadSignature:
            raise ForbiddenException("The confirmation is not valid.")
        if data.get("u") != actor.user_id or data.get("a") != action or data.get("t") != str(target):
            raise ForbiddenException("The confirmation does not match this action.")
        return data.get("p") or {}
