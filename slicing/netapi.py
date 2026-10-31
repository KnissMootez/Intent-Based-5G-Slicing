"""Internal API of the network container: run a verification on request.

The agent container is unprivileged and has no Mininet, so it sends slice files
here. Each run is its own process, one at a time. Not published outside the stack.

    uvicorn slicing.netapi:app --host 0.0.0.0 --port 8001
"""

import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Response
from pydantic import BaseModel

from slicing.spec import SliceFile

app = FastAPI(title="Slicing network (internal)")
one_at_a_time = Lock()  # the test copy has fixed node names: only one can exist


class VerifyRequest(BaseModel):
    slice_file: SliceFile
    duration: int = 10


@app.post("/verify")
def verify(request: VerifyRequest) -> Response:
    with one_at_a_time, tempfile.TemporaryDirectory() as tmp:
        slices = Path(tmp) / "slices.json"
        result = Path(tmp) / "result.json"
        slices.write_text(request.slice_file.model_dump_json())
        run = subprocess.run(
            [sys.executable, "-m", "slicing.verify", str(slices)]
            + ["--duration", str(request.duration), "--json-out", str(result)],
            capture_output=True,
            text=True,
        )
        if not result.exists():
            return Response(run.stderr[-2000:], status_code=500, media_type="text/plain")
        # Passed through as text: a lost-ping latency is Infinity, which strict JSON
        # encoders refuse. The agent is the only client and parses it with Python.
        return Response(result.read_text(), media_type="application/json")
