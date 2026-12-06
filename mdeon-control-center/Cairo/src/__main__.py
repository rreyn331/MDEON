# __main__.py
from window import ControlCenterWindow, get_window_backend


def main():
    if get_window_backend() == "gtk":
        ControlCenterWindow.run_gtk()
    else:
        app = ControlCenterWindow()
        app.run()


if __name__ == "__main__":
    main()