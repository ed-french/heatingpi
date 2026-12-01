import logging
if __name__=="__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(threadName)s] %(levelname)s %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")


from flask import Flask, request

import simpler

main_state=simpler.MainState()
main_state.start()


app=Flask(__name__)


@app.route("/")
def index():
    # returns the state string as a text/plain response
    response=app.response_class(
        response=str(main_state),
        status=200,
        mimetype="text/plain"
    )
    return response











if __name__=="__main__":
    # If the web server can't start (e.g. port in use) or ever stops, don't leave the
    # serial thread keeping a half-dead process alive: relays off and let systemd restart us.
    try:
        app.run(host="0.0.0.0",port=8181)
    finally:
        simpler.fail_safe_exit("status web server stopped")