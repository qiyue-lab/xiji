import os
from pathlib import Path

import uvicorn


if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    os.chdir(root)
    uvicorn.run(
        "app.main:app",
        host=os.getenv("APP_HOST", "127.0.0.1"),
        port=int(os.getenv("APP_PORT", "8000")),
        reload=os.getenv("APP_RELOAD", "1") == "1",
    )
