if __package__:
    from .test_mcp import McpCase, ToolError, demo_gateway, variable_map
else:
    from test_mcp import McpCase, ToolError, demo_gateway, variable_map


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

    def test_batch_checks_all_permissions_before_writing(self):
        with demo_gateway() as (app, _, toolkit, _):
            target = "demo-a"
            variables = variable_map(toolkit, target)
            first, second = (variables[name]["key"] for name in ("speed_pid.kp", "test"))
            items = [{"key": first, "value": 2}, {"key": second, "value": 3}]
            toggle(toolkit, target, first, True)
            self.assertToolError("VARIABLE_NOT_ALLOWED", toolkit.write_parameters, target, items)
            self.assertFalse(app.state.bench.devices[target].writes)

    def test_revoke_or_reconnect_between_items(self):
        for change in ("revoke", "reconnect"):
            with self.subTest(change=change), demo_gateway() as (app, _, toolkit, _):
                target = "demo-a"
                variables = variable_map(toolkit, target)
                first, second = (variables[name]["key"] for name in ("speed_pid.kp", "test"))
                items = [{"key": first, "value": 2}, {"key": second, "value": 3}]
                toolkit.set_write_permissions(target, [first, second], True)
                backend = app.state.bench.devices[target].backend
                send = toolkit.client.request

                def change_after_first(method, route, *, params=None, body=None):
                    result = send(method, route, params=params, body=body)
                    if body and body.get("action") == "write" and body.get("key") == first:
                        if change == "revoke":
                            toggle(toolkit, target, second, False)
                        else:
                            backend.reconnect()
                    return result

                toolkit.client.request = change_after_first
                with self.assertRaises(ToolError) as caught:
                    toolkit.write_parameters(target, items)
                error = caught.exception
                self.assertEqual(error.details["status"], 409)
                if change == "revoke":
                    self.assertEqual(error.code, "REVISION_CONFLICT")
                else:
                    self.assertIn("连接已切换", error.details["gateway_detail"])
                self.assertEqual(error.details["key"], second)
                self.assertEqual([r["key"] for r in error.details["results"]], [first])
                self.assertEqual(backend.counters.get("WRITE"), 1)

    def test_gateway_rechecks_ram_and_flash_permission_after_revocation(self):
        with demo_gateway() as (app, _, toolkit, _):
            target = "demo-a"
            key = variable_map(toolkit, target)["speed_pid.kp"]["key"]
            toggle(toolkit, target, key, True)
            toggle(toolkit, target, key, False)

            # Use the current revision so a stale snapshot cannot mask a missing permission check.
            snapshot = toolkit._snapshot()
            device = toolkit._find_device(snapshot, target)
            for persist in (False, True):
                with self.subTest(persist=persist):
                    error = self.assertToolError(
                        "GATEWAY_CONFLICT", toolkit._workspace, snapshot, device, "write",
                        key=key, index=device["active_index"], value=1, persist=persist)
                    self.assertIn("未允许 MCP 修改", error.details["gateway_detail"])
            self.assertFalse(app.state.bench.devices[target].writes)
