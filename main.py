import uvicorn

from config import settings
from logger import logger
from server.app import app


def main() -> None:
    logger.info(f"Starting MovieBox Addon on {settings.HOST}:{settings.PORT}")
    uvicorn.run(
        app,
        host=settings.HOST,
        port=settings.PORT,
        timeout_keep_alive=65,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
