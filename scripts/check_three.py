from pymavlink import mavutil

ports = [5760, 5770, 5780]
for port in ports:
    link = mavutil.mavlink_connection(f"tcp:127.0.0.1:{port}")
    hb = link.wait_heartbeat(timeout=15)
    if hb is None:
        print(f"port {port}: no heartbeat")
    else:
        print(f"port {port}: heartbeat from system ID {link.target_system}")