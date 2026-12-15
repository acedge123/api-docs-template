import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from rest_framework.authtoken.models import Token

from control_plane.acp.router import create_manage_router
from control_plane.acp.types import ActionDef, Pack
from control_plane.control_plane_adapter import AuthorizationResponse
from control_plane.models import UserTenantMapping
from control_plane.repo_b_audit_adapter import RepoBAuditAdapter


@pytest.mark.api
@pytest.mark.views
class TestControlPlaneManage:
    @pytest.mark.parametrize("dry_run", [True, False])
    def test_governance_uses_non_secret_actor_identifier(self, db, monkeypatch, dry_run):
        user = get_user_model().objects.create_user(username="acp_actor_test")
        token = Token.objects.get(user=user)
        UserTenantMapping.objects.create(user=user, tenant_uuid=str(uuid4()))
        audit_post = Mock()
        monkeypatch.setattr("control_plane.repo_b_audit_adapter.requests.post", audit_post)
        governance = Mock()
        governance.authorize.return_value = AuthorizationResponse(
            "decision-test", "allow", "test"
        )
        governance.get_usage.return_value = SimpleNamespace(
            tier="paid", calls_used=0, calls_limit=100
        )
        handler = Mock(return_value={"data": {"preview": dry_run}})
        action = "domain.leadscoring.leads.create"
        router = create_manage_router(
            audit_adapter=RepoBAuditAdapter(
                governance_url="https://governance.example",
                kernel_api_key="synthetic-kernel-key",
            ),
            idempotency_adapter=None,
            rate_limit_adapter=None,
            ceilings_adapter=None,
            bindings={},
            packs=[
                Pack(
                    name="leadscoring",
                    actions=[
                        ActionDef(
                            name=action,
                            scope="manage.domain",
                            description="Test scoring",
                            params_schema={},
                            supports_dry_run=True,
                        )
                    ],
                    handlers={action: handler},
                )
            ],
            control_plane=governance,
        )

        result = router(
            {"action": action, "dry_run": dry_run},
            {"request": SimpleNamespace(headers={"X-API-Key": token.key})},
        )

        assert result["ok"] is True
        assert token.key not in json.dumps(result)
        actor_id = f"drf-user:{user.pk}"
        assert handler.call_args.args[1]["api_key_id"] == actor_id
        audit_post.assert_called_once()
        audit_payload = audit_post.call_args.kwargs["json"]
        assert audit_payload["actor"] == {"type": "api_key", "id": actor_id}
        assert token.key not in json.dumps(audit_payload)
        if dry_run:
            governance.authorize.assert_not_called()
        else:
            governance.authorize.assert_called_once()
            authorization_payload = governance.authorize.call_args.args[0].to_dict()
            assert authorization_payload["actor"] == {
                "type": "api_key",
                "id": actor_id,
                "api_key_id": actor_id,
            }
            assert token.key not in json.dumps(authorization_payload)

    def test_meta_actions_ok(self, client, db):
        user = get_user_model().objects.create_user(username="acp_test", password="pw")
        token = Token.objects.get(user=user)

        resp = client.post(
            "/api/manage",
            data=json.dumps({"action": "meta.actions"}),
            content_type="application/json",
            **{"HTTP_X_API_KEY": token.key},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["request_id"]
        assert "data" in body
        assert "actions" in body["data"]

    def test_invalid_json(self, client, db):
        user = get_user_model().objects.create_user(username="acp_test2", password="pw")
        token = Token.objects.get(user=user)

        resp = client.post(
            "/api/manage",
            data="{not json}",
            content_type="application/json",
            **{"HTTP_X_API_KEY": token.key},
        )
        assert resp.status_code == 400
        body = resp.json()
        assert body["ok"] is False
        assert body["code"] == "VALIDATION_ERROR"

    def test_missing_api_key(self, client):
        resp = client.post(
            "/api/manage",
            data=json.dumps({"action": "meta.actions"}),
            content_type="application/json",
        )
        assert resp.status_code == 401
        body = resp.json()
        assert body["ok"] is False
        assert body["code"] == "INVALID_API_KEY"

    def test_questions_upsert_and_list_and_lead_dry_run(self, client, db):
        user = get_user_model().objects.create_user(username="acp_test3", password="pw")
        token = Token.objects.get(user=user)

        upsert = client.post(
            "/api/manage",
            data=json.dumps(
                {
                    "action": "domain.leadscoring.questions.upsert_bulk",
                    "params": {
                        "questions": [
                            {
                                "number": 1,
                                "text": "What is your goal?",
                                "field_name": "goal",
                                "type": "CH",
                                "choices": [
                                    {"text": "Buy", "slug": "buy", "value": 1},
                                    {"text": "Refinance", "slug": "refi", "value": 0},
                                ],
                            }
                        ]
                    },
                }
            ),
            content_type="application/json",
            **{"HTTP_X_API_KEY": token.key},
        )
        assert upsert.status_code == 200
        upsert_body = upsert.json()
        assert upsert_body["ok"] is True
        assert upsert_body["data"]["questions"]["created"] == 1

        listed = client.post(
            "/api/manage",
            data=json.dumps({"action": "domain.leadscoring.questions.list"}),
            content_type="application/json",
            **{"HTTP_X_API_KEY": token.key},
        )
        assert listed.status_code == 200
        listed_body = listed.json()
        assert listed_body["ok"] is True
        assert len(listed_body["data"]) == 1
        assert listed_body["data"][0]["field_name"] == "goal"
        assert len(listed_body["data"][0]["choices"]) == 2

        # Lead create dry_run should score without writing
        lead_preview = client.post(
            "/api/manage",
            data=json.dumps(
                {
                    "action": "domain.leadscoring.leads.create",
                    "dry_run": True,
                    "params": {"answers": [{"field_name": "goal", "response": "buy"}]},
                }
            ),
            content_type="application/json",
            **{"HTTP_X_API_KEY": token.key},
        )
        assert lead_preview.status_code == 200
        lead_body = lead_preview.json()
        assert lead_body["ok"] is True
        assert lead_body["data"]["preview"] is True
