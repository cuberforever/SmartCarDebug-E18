from test_mcp import McpCase, demo_gateway, variable_map, ToolError

def toggle(toolkit, device_id, key, allowed):
    snapshot = toolkit._snapshot()
    device = toolkit._find_device(snapshot, device_id)
    return toolkit._workspace(snapshot, device, "mcp_permission", client_id="workbench",
                              index=device["active_index"], key=key, allowed=allowed)


class WritePermissionTests(McpCase):
    def test_toggle_host_and_edge(self):
        for mode, target in [("host", "demo-a"), ("edge", "edge-test-mcu")]:
            with self.subTest(mode=mode), demo_gateway(mode) as (app, client, toolkit, folder):
                key = variable_map(toolkit, target)["speed_pid.kp"]["key"]
                args = {"device_id": target, "items": [{"key": key, "value": 1.25}]}
                def write():
                    return toolkit.call_tool("smartcar_write_parameters", args)
                self.assertToolError("VARIABLE_NOT_ALLOWED", write)
                toggle(toolkit, target, key, True)
                self.assertEqual(toolkit.write_authorization_status()["write"]["variables"], [key])
                for _ in range(2):
                    self.assertEqual(write()["results"][0]["readback_value"], 1.25)
                toggle(toolkit, target, key, False)
                self.assertToolError("VARIABLE_NOT_ALLOWED", write)
                self.assertFalse(toolkit.write_authorization_status()["write"]["enabled"])

    def test_revoke_between_items(self):
        with demo_gateway("host") as (app, client, toolkit, folder):
            target = "demo-a"
            variables = variable_map(toolkit, target)
            first, second = [variables[name]["key"] for name in ("speed_pid.kp", "test")]
            items = [{"key": first, "value": 2}, {"key": second, "value": 3}]
            toggle(toolkit, target, first, True)
            self.assertToolError("VARIABLE_NOT_ALLOWED", toolkit.write_parameters, target, items)
            self.assertFalse(app.state.bench.devices[target].writes)
            toggle(toolkit, target, second, True)
            send = toolkit.client.request

            def revoke(method, route, *, params=None, body=None):
                result = send(method, route, params=params, body=body)
                if body and body.get("action") == "write" and body.get("key") == first:
                    toggle(toolkit, target, second, False)
                return result

            toolkit.client.request = revoke
            self.assertToolError("REVISION_CONFLICT", toolkit.write_parameters, target, items)
            self.assertEqual(list(app.state.bench.devices[target].writes), [first])

    def test_gateway_rechecks_shared_permission_and_session(self):
        with demo_gateway("host") as (_, client, toolkit, folder):
            target = "demo-a"
            key = variable_map(toolkit, target)["speed_pid.kp"]["key"]
            snapshot = toolkit._snapshot()
            device = toolkit._find_device(snapshot, target)
            def send(action, **fields):
                return toolkit._workspace(snapshot, device, action, key=key, index=device["active_index"], **fields)
            with self.assertRaises(ToolError):
                send("write", value=1)
            self.assertToolError("SESSION_MISMATCH", toolkit.set_write_permissions,
                                 target, [key], True, session_id="stale")
            self.assertToolError("INDEX_MISMATCH", toolkit.set_write_permissions,
                                 target, [key], True, index_digest="stale")
            self.assertFalse(toolkit.write_authorization_status()["write"]["enabled"])
            toolkit.set_write_permissions(target, [key], True)
            self.assertEqual(toolkit.write_authorization_status()["write"]["variables"], [key])
            snapshot = toggle(toolkit, target, key, False)
            with self.assertRaises(ToolError):
                send("write", value=1)
