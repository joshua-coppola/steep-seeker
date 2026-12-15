from core.web.management_app import create_management_app

app = create_management_app()

if __name__ == "__main__":
    # loopback only: the admin app has no auth, so it must not be reachable
    # from other machines on the network
    app.run(host="127.0.0.1", port=5000, debug=False)
