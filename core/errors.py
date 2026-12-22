class DomainError(ValueError):
    def __init__(self, code: str, message: str = "", status: int = 400):
        self.code, self.message, self.status = code, message or code, status
        super().__init__(self.message)


class MissingTenant(DomainError):
    def __init__(self):
        super().__init__("tenant_required", "Επιλέξτε τον χώρο της επιχείρησής σας.", 404)
