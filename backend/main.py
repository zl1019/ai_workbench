import uvicorn

from app.api import HOST, PORT, app


def main() -> None:
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
