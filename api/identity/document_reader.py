"""Read-only access for a shared dataset image, thumbnail or document preview."""

from dataclasses import dataclass

from api.identity.principal import Principal


@dataclass(frozen=True, slots=True)
class SharedDocumentReader:
    tenant_id: str

    @property
    def platform_user_id(self) -> str:
        """Account beta tokens use the issuing tenant's owner membership."""
        return self.tenant_id


type DocumentReader = Principal | SharedDocumentReader
