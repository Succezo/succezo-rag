class RagosError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message); self.code=code; self.message=message; self.status=status
class AuthError(RagosError):
    def __init__(self, m="unauthorized"): super().__init__("unauthorized", m, 401)
class Forbidden(RagosError):
    def __init__(self, m="forbidden"): super().__init__("forbidden", m, 403)
class NotFound(RagosError):
    def __init__(self, m="not found"): super().__init__("not_found", m, 404)
class QuotaError(RagosError):
    def __init__(self, m="quota exceeded"): super().__init__("quota_exceeded", m, 429)
