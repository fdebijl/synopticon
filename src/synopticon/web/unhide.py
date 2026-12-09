"""Restore a person's visibility in a configured Synology Photos space."""

from typing import Annotated, Literal

from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from ..syno.client import SynoApiError, SynoError
from ..syno.writeback import SynoWriter


class UnhideRequest(BaseModel):
    space: Literal["personal", "shared"]
    person_id: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
    confirm: StrictBool = False


def register_unhide_route(app, settings, conn, session, invalidate):
    @app.post("/api/utilities/persons/unhide")
    def unhide_person(body: UnhideRequest):
        if not body.confirm:
            return JSONResponse(
                {"error": "Confirm before unhiding the person.", "requirement": "confirm"},
                status_code=428,
            )
        if body.space not in settings.nas.spaces:
            return JSONResponse({"error": "Space is not configured."}, status_code=422)
        try:
            with session.use() as client:
                c = conn()
                try:
                    writer = SynoWriter(client, c, body.space, action_prefix="unhide")
                    result = writer.set_show(body.person_id, True)
                    if not result.success:
                        return JSONResponse(
                            {"error": "NAS rejected the write", "code": result.error_code},
                            status_code=502,
                        )
                    c.execute(
                        "UPDATE persons SET show = 1 WHERE space = ? AND id = ?",
                        (body.space, body.person_id),
                    )
                    c.commit()
                    invalidate(body.space)
                finally:
                    c.close()
        except SynoError as exc:
            detail = {"error": str(exc)}
            if isinstance(exc, SynoApiError):
                detail["code"] = exc.code
            return JSONResponse(detail, status_code=502)
        return {"ok": True, "space": body.space, "person_id": body.person_id}
