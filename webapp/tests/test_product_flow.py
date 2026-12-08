import re
import unittest
from pathlib import Path
from unittest import mock

import app


WEBAPP = Path(__file__).resolve().parents[1]


class ProductSurfaceTests(unittest.TestCase):
    def test_runtime_model_is_deepseek_v4_flash(self):
        with mock.patch.object(app.kb, "load_config", return_value={}):
            client = app.make_client(api_key_override="example-personal-key")

        self.assertEqual(client.model, "deepseek-v4-flash")

    def test_conversation_surfaces_use_evidence_based_prompts_without_corpus(self):
        server = (WEBAPP / "app.py").read_text(encoding="utf-8")
        prompt_code = (WEBAPP / "prompts.py").read_text(encoding="utf-8")

        self.assertNotIn("literary_corpus", server)
        self.assertNotIn("voice_guidance", prompt_code)
        self.assertIn("不能为了简短牺牲深度", prompt_code)
        self.assertIn("严格区分事实、合理推断和猜测", prompt_code)
        self.assertIn("情绪和关系对话不要强行加入英文", prompt_code)

    def test_primary_navigation_is_reduced_to_four_outcomes(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        nav = re.search(r'<nav id="nav">(.*?)</nav>', html, re.DOTALL).group(1)
        primary = nav.split('<details class="nav-more">', 1)[0]
        views = re.findall(r'data-view="([^"]+)"', primary)

        self.assertEqual(views, ["today", "chat", "dashboard", "reflections"])

    def test_core_action_and_preview_surfaces_exist(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        required_ids = {
            "view-today",
            "action-focus",
            "actions-active",
            "actions-done",
            "gaps-open",
            "gaps-done",
            "action-complete-modal",
            "action-evidence",
            "distill-preview-modal",
            "distill-preview-body",
        }

        for element_id in required_ids:
            with self.subTest(element_id=element_id):
                self.assertIn(f'id="{element_id}"', html)

    def test_actions_and_gaps_share_one_progress_surface(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        today = re.search(
            r'<section id="view-today".*?</section>',
            html,
            re.DOTALL,
        ).group(0)
        nav = re.search(r'<nav id="nav">(.*?)</nav>', html, re.DOTALL).group(1)

        self.assertIn("待推进", today)
        self.assertIn("最近进展", today)
        self.assertIn('id="actions-active"', today)
        self.assertIn('id="gaps-open"', today)
        self.assertIn('id="actions-done"', today)
        self.assertIn('id="gaps-done"', today)
        self.assertNotIn('data-view="gaps"', nav)
        self.assertNotIn('id="view-gaps"', html)

    def test_login_has_open_registration_and_no_invite_input(self):
        html = (WEBAPP / "login.html").read_text(encoding="utf-8")

        self.assertIn("无需邀请码", html)
        self.assertNotIn('id="invite"', html)
        self.assertNotIn('"invite":', html)

    def test_public_page_shows_results_process_and_privacy_before_registration(self):
        html = (WEBAPP / "login.html").read_text(encoding="utf-8")
        privacy = (WEBAPP / "privacy.html").read_text(encoding="utf-8")

        self.assertIn('id="product-sample"', html)
        self.assertIn("可核对的观察", html)
        self.assertIn("今天能开始的下一步", html)
        self.assertIn("完成后留下证据", html)
        self.assertIn('href="/privacy"', html)
        self.assertIn("产品后台不提供读取用户正文", html)
        self.assertIn("服务器系统管理员", privacy)
        self.assertIn("账户数据包", privacy)
        self.assertIn("Obsidian Vault", privacy)

    def test_settings_exposes_export_and_guarded_account_deletion(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('href="/api/account/export"', html)
        self.assertIn('href="/api/obsidian/export"', html)
        self.assertIn('id="delete-account-password"', html)
        self.assertIn('id="delete-account-confirmation"', html)
        self.assertIn('id="btn-delete-account"', html)
        self.assertIn('id="account-storage-summary"', html)
        self.assertIn('id="local-data-status"', html)
        self.assertIn('id="btn-localize-data"', html)
        self.assertIn('id="btn-export-local-data"', html)
        self.assertIn('id="btn-import-local-data"', html)
        self.assertIn('href="/privacy"', html)
        self.assertIn('$$("#view-settings .owner-only")', script)
        self.assertIn('confirmation !== "永久删除"', script)
        self.assertIn('fetch("/api/account/delete"', script)

    def test_chat_accepts_text_documents_without_image_or_legacy_doc_uploads(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        server = (WEBAPP / "app.py").read_text(encoding="utf-8")

        self.assertIn('id="btn-chat-document"', html)
        self.assertIn('accept=".docx,.txt,.md,.markdown,', html)
        self.assertNotIn('accept=".doc,', html)
        self.assertNotIn('image/', re.search(r'id="chat-document-input"[^>]+', html).group(0))
        self.assertIn('fetch("/api/document/extract"', script)
        self.assertIn("document_ingest.prepare_chat_messages", server)
        self.assertIn("currentChatDocumentCount()", script)

    def test_chat_feedback_and_personal_memory_are_scene_specific_and_user_controlled(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        server = (WEBAPP / "app.py").read_text(encoding="utf-8")
        memory = (WEBAPP / "conversation_memory.py").read_text(encoding="utf-8")
        kb_code = (WEBAPP / "kb.py").read_text(encoding="utf-8")

        self.assertIn('id="view-conversation-memory"', html)
        self.assertIn("AI 对我的了解", html)
        self.assertIn("保留这种回法", html + script)
        self.assertIn("换一种", html + script)
        self.assertIn('data-feedback-reason="templated"', html)
        self.assertIn('fetch("/api/response-feedback/alternative"', script)
        self.assertIn('path == "/api/conversation-memory"', server)
        self.assertIn("runtime_context(data, latest_user_text)", server)
        self.assertIn("[:4]", memory)
        self.assertIn("if len(matches) < 3", memory)
        self.assertIn('candidate["status"] = "accepted"', memory)
        self.assertNotIn("build_response_preference_block", kb_code)
        self.assertNotIn("response_preferences", kb_code)

    def test_owner_can_manage_account_limits_without_content_access(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        server = (WEBAPP / "app.py").read_text(encoding="utf-8")

        self.assertIn('class="panel owner-only account-limit-panel"', html)
        self.assertIn('id="account-limit-list"', html)
        self.assertIn('fetch("/api/admin/account-limits"', script)
        self.assertIn('fetch("/api/admin/account-limit"', script)
        self.assertIn('path == "/api/admin/account-limits"', server)
        self.assertIn("不提供任何用户正文", html)

    def test_personal_deepseek_key_is_encrypted_for_cross_device_sync_and_cannot_bypass_quota(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        crypto_script = (WEBAPP / "static" / "personal-key-sync.js").read_text(encoding="utf-8")
        server = (WEBAPP / "app.py").read_text(encoding="utf-8")
        privacy = (WEBAPP / "privacy.html").read_text(encoding="utf-8")
        login = (WEBAPP / "login.html").read_text(encoding="utf-8")

        self.assertIn('id="personal-ds-key"', html)
        self.assertIn('id="personal-key-password"', html)
        self.assertIn('id="btn-test-save-personal-key"', html)
        self.assertIn('id="btn-restore-personal-key"', html)
        self.assertIn('id="personal-key-onboarding-modal"', html)
        self.assertIn('id="btn-onboarding-save-key"', html)
        self.assertIn("https://platform.deepseek.com/api_keys", html)
        self.assertNotIn('id="personal-key-onboarding-close"', html)
        self.assertIn("使用个人 Key 不会增加次数", html)
        self.assertIn("如需调整每日限额，请联系站长", html)
        self.assertNotIn('/static/wecom-owner-qr.jpg', html)
        self.assertIn("deepseek-key:${accountId}", script)
        self.assertIn("X-DeepSeek-Api-Key", script + server)
        self.assertIn('fetch("/api/personal-key/test"', script)
        self.assertIn('fetch("/api/personal-key/sync"', script + login)
        self.assertIn('name: "PBKDF2"', crypto_script)
        self.assertIn('name: "AES-GCM"', crypto_script)
        self.assertIn("310000", crypto_script)
        self.assertIn("personal_key_envelopes", (WEBAPP / "auth.py").read_text(encoding="utf-8"))
        self.assertIn("_consume_model_quota(user)", server)
        self.assertIn("PERSONAL_KEY_REQUIRED_PATHS", server)
        self.assertIn("self._personal_api_key(required=True)", server)
        self.assertIn('m.id === "personal-key-onboarding-modal"', script)
        self.assertIn("服务器保存密文、盐和随机 IV", privacy)
        self.assertNotIn("不写入服务器数据库", privacy)
        for path in (
            "/api/chat",
            "/api/response-feedback/alternative",
            "/api/distill",
            "/api/reflect",
            "/api/chatlog/analyze",
            "/api/relation-chat",
        ):
            pattern = rf'fetch\("{re.escape(path)}".*?headers:\s*aiRequestHeaders'
            self.assertRegex(script, re.compile(pattern, re.DOTALL))

    def test_chat_model_switch_offers_only_flash_and_pro(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        server = (WEBAPP / "app.py").read_text(encoding="utf-8")

        self.assertEqual(html.count('data-chat-model="deepseek-v4-flash"'), 1)
        self.assertEqual(html.count('data-chat-model="deepseek-v4-pro"'), 1)
        self.assertIn("X-DeepSeek-Model", script + server)
        self.assertIn("ALLOWED_CHAT_MODELS", script)
        self.assertIn("ALLOWED_PERSONAL_MODELS", server)
        self.assertIn("localStorage.setItem(chatModelStorageKey(currentAccount.id), model)", script)

    def test_owner_metrics_surface_only_uses_aggregate_milestones(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        privacy = (WEBAPP / "privacy.html").read_text(encoding="utf-8")

        self.assertIn('class="panel owner-only product-metrics-panel"', html)
        self.assertIn('id="product-metrics-summary"', html)
        self.assertIn('id="server-storage-summary"', html)
        self.assertIn('id="product-funnel"', html)
        self.assertIn('fetch("/api/product-metrics")', script)
        self.assertIn("公开页访问次数", script)
        self.assertIn("上一步转化", script)
        self.assertIn("不采集正文、邮箱、搜索词或 IP", html)
        self.assertIn("这些事件不包含对话正文、邮箱、搜索词、卡片内容或 IP", privacy)

    def test_large_photos_and_chat_imports_are_reduced_before_upload(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('accept="image/jpeg,image/png,image/webp"', html)
        self.assertIn("prepareMemoryPhoto", script)
        self.assertIn("MEMORY_MAX_EDGE = 1600", script)
        self.assertIn("CHAT_IMPORT_MAX_BYTES", script)
        self.assertIn("if (!response.ok || result.error)", script)
        self.assertIn("indexedDB.open(LOCAL_DATA_DB", script)
        self.assertIn('storage_mode: "local"', script)
        self.assertIn("migrateExistingPrivateData", script)
        self.assertIn("exportLocalPrivateData", script)
        self.assertIn("importLocalPrivateData", script)

    def test_public_copy_presents_the_product_as_available_not_a_trial(self):
        html = (WEBAPP / "login.html").read_text(encoding="utf-8")

        self.assertIn("免费注册，不需要邀请码或激活码", html)
        self.assertNotIn("开放体验", html)
        self.assertNotIn("体验版", html)

    def test_knowledge_network_uses_classic_card_topic_graph(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        dashboard = re.search(
            r'<section id="view-dashboard".*?</section>',
            html,
            re.DOTALL,
        ).group(0)
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn("知识网络", dashboard)
        self.assertIn("悬停查看关联，点击卡片看详情", dashboard)
        self.assertIn('id="graph"', dashboard)
        self.assertNotIn('id="network-detail"', dashboard)
        self.assertNotIn('class="network-shell"', dashboard)
        self.assertNotIn('id="knowledge-search"', dashboard)
        self.assertNotIn('id="network-type-tabs"', dashboard)
        self.assertIn("renderGraph(); renderPortrait();", script)

    def test_classic_network_keeps_weak_branches_within_a_soft_viewport(self):
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn("let L = l.strong ? 82 : 112", script)
        self.assertIn("const spring = d > L * 1.7", script)
        self.assertIn("const centerPull = degree <= 1 ? 0.011 : 0.007", script)
        self.assertIn("柔性边界", script)
        self.assertNotIn("l.strong ? 90 : 145", script)

    def test_knowledge_has_unified_search_for_core_record_types(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")

        for element_id in ("knowledge-query", "knowledge-kind", "knowledge-search-results"):
            with self.subTest(element_id=element_id):
                self.assertIn(f'id="{element_id}"', html)
        for kind in ("card", "action", "evidence", "gap"):
            with self.subTest(kind=kind):
                self.assertIn(f'value="{kind}"', html)
        self.assertIn("function knowledgeSearchItems()", script)
        self.assertIn("function renderKnowledgeSearch()", script)
        self.assertIn("renderKnowledgeSearch(); renderGraph();", script)

    def test_cards_gaps_and_actions_have_clickable_evidence_chain(self):
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        stylesheet = (WEBAPP / "static" / "style.css").read_text(encoding="utf-8")

        self.assertIn("function actionSourceRecord(action)", script)
        self.assertIn('class="action-source action-source-link"', script)
        self.assertIn('class="source-chain-list"', script)
        self.assertIn("后续行动与证据", script)
        self.assertIn("完成证据：", script)
        self.assertIn('class="gap-linked-action"', script)
        self.assertIn("function jumpToTodayEntity(kind, targetId)", script)
        self.assertIn(".source-chain-item", stylesheet)
        self.assertIn(".gap-linked-action", stylesheet)

    def test_first_run_flow_offers_editable_conversation_starters(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('id="first-run"', html)
        self.assertIn("说出困惑", html)
        self.assertIn("确认沉淀", html)
        self.assertIn("推进并验证", html)
        self.assertGreaterEqual(html.count("data-starter-prompt="), 3)
        self.assertIn("function startGuidedChat(prompt)", script)
        self.assertIn("内容只会在你点击发送后交给导师", script)

    def test_pending_chat_is_scoped_to_the_signed_in_account(self):
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn("function loadChatForAccount(account)", script)
        self.assertIn("`chat:${account.id}`", script)
        self.assertIn("loadChatForAccount(d);", script)
        self.assertNotIn('JSON.parse(localStorage.getItem("chat") || "[]")', script)

    def test_successful_distill_leads_to_the_first_created_result(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        stylesheet = (WEBAPP / "static" / "style.css").read_text(encoding="utf-8")

        self.assertIn('id="distill-preview-title"', html)
        self.assertIn('id="distill-preview-intro"', html)
        self.assertIn("function showDistillSuccess(data)", script)
        self.assertIn("function followDistillResult()", script)
        self.assertIn("data.created_ids", script)
        self.assertIn("去推进这一步", script)
        self.assertIn("showDistillSuccess(data);", script)
        self.assertIn(".distill-success-next", stylesheet)

    def test_action_completion_records_learning_and_requires_gap_confirmation(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        stylesheet = (WEBAPP / "static" / "style.css").read_text(encoding="utf-8")

        for element_id in ("action-learning", "action-resolve-source", "action-resolve-gap"):
            with self.subTest(element_id=element_id):
                self.assertIn(f'id="{element_id}"', html)
        self.assertIn("resolve_source_gap", script)
        self.assertIn("source_gap_resolved", script)
        self.assertIn("这次说明", script)
        self.assertIn(".action-resolve-source", stylesheet)
        self.assertIn(".action-learning", stylesheet)

    def test_today_page_is_a_data_driven_return_brief(self):
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        stylesheet = (WEBAPP / "static" / "style.css").read_text(encoding="utf-8")

        self.assertIn("function latestReturnRecord()", script)
        self.assertIn("function activeActionsSorted()", script)
        self.assertIn("function openReturnTarget(kind, targetId)", script)
        self.assertIn("上次留下", script)
        self.assertIn("现在最该做", script)
        self.assertIn("需要回看", script)
        self.assertIn("行动已过计划", script)
        self.assertIn("问题搁置超过一周", script)
        self.assertIn("data-return-kind=", script)
        self.assertIn(".today-summary-card.return-card", stylesheet)
        self.assertIn(".today-summary-card.return-card.attention", stylesheet)

    def test_reflection_page_explains_timing_sources_and_next_step(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        stylesheet = (WEBAPP / "static" / "style.css").read_text(encoding="utf-8")

        self.assertIn('id="reflection-readiness"', html)
        self.assertIn('id="reflect-push-wrap"', html)
        self.assertIn("function renderReflectionReadiness()", script)
        self.assertIn("当前可作为依据的记录", script)
        self.assertIn("完成证据", script)
        self.assertIn("回到今日推进", script)
        self.assertIn("readiness.state === \"unchanged\"", script)
        self.assertIn(".reflection-readiness", stylesheet)
        self.assertIn(".reflection-next", stylesheet)

    def test_portrait_is_evidence_based_and_user_correctable(self):
        html = (WEBAPP / "index.html").read_text(encoding="utf-8")
        script = (WEBAPP / "static" / "app.js").read_text(encoding="utf-8")
        stylesheet = (WEBAPP / "static" / "style.css").read_text(encoding="utf-8")
        tabs = re.search(r"const PT_TABS = \[(.*?)\];", script, re.DOTALL).group(1)

        for element_id in (
            "portrait-feedback-modal",
            "portrait-feedback-claim",
            "portrait-feedback-note",
            "portrait-feedback-save",
        ):
            with self.subTest(element_id=element_id):
                self.assertIn(f'id="{element_id}"', html)
        self.assertIn("function portraitObservationCards(", script)
        self.assertIn("function wirePortraitEvidence(", script)
        self.assertIn("/api/portrait-feedback", script)
        self.assertIn("没有异议无需逐条确认", script)
        self.assertIn("不准确？修正这条理解", script)
        self.assertNotIn("data-portrait-confirm", script)
        self.assertIn("成长星轨", script)
        self.assertIn("change-orbit-chart", script)
        self.assertIn("data-activity-scroll", script)
        self.assertIn("function portraitClueMapMarkup", script)
        self.assertIn("portrait-clue-map", script)
        self.assertIn("data-portrait-clue", script)
        self.assertIn("PORTRAIT_ACTIVITY_WINDOW = 12", script)
        self.assertIn('data-activity-window="older"', script)
        self.assertIn('data-activity-window="newer"', script)
        self.assertIn("横轴不会无限变长", script)
        self.assertNotIn('"radar"', tabs)
        self.assertNotIn('"behavior"', tabs)
        self.assertIn(".portrait-observation", stylesheet)
        self.assertIn(".portrait-correction", stylesheet)
        self.assertIn(".change-orbit-chart", stylesheet)
        self.assertIn(".change-signal-core", stylesheet)
        self.assertIn(".portrait-clue-map", stylesheet)
        self.assertIn(".portrait-clue-node", stylesheet)
        self.assertIn(".change-orbit-window", stylesheet)
        self.assertIn("恢复系统原观察", html)


class DistillConfirmationTests(unittest.TestCase):
    def setUp(self):
        app._pending_distills.clear()

    def tearDown(self):
        app._pending_distills.clear()

    def test_preview_is_user_scoped_and_one_time(self):
        result = {"cards": [{"title": "一条待确认认知"}]}
        token = app.store_distill_preview(7, result)

        self.assertIsNone(app.take_distill_preview(8, token))
        self.assertEqual(app.take_distill_preview(7, token), result)
        self.assertIsNone(app.take_distill_preview(7, token))

    def test_apply_handler_writes_only_for_valid_preview_token(self):
        result = {"cards": [{"title": "确认后保存"}]}
        token = app.store_distill_preview(7, result)
        handler = object.__new__(app.Handler)
        handler._read_json = lambda: {"preview_token": token}
        sent = []
        handler._send_json = lambda payload, status=200, **_: sent.append((status, payload))

        with mock.patch.object(
            app.kb,
            "apply_distill",
            return_value={"cards": 1, "actions": 0, "gaps": 0},
        ) as apply_distill:
            handler._handle_distill_apply({"id": 7})

        apply_distill.assert_called_once_with(result)
        self.assertEqual(sent[0][0], 200)
        self.assertTrue(sent[0][1]["has_content"])


class ReflectionHandlerTests(unittest.TestCase):
    def test_unchanged_sources_reuse_latest_reflection_without_calling_model(self):
        latest = {
            "date": "2026-07-20",
            "data": {"friend_words": "继续推进。"},
            "text": "成长反思",
            "source_signature": "same",
            "source_stats": {"cards": 3, "evidence": 1, "gaps": 0, "actions": 1},
        }
        handler = object.__new__(app.Handler)
        handler._read_json = lambda: {"push": True}
        sent = []
        handler._send_json = lambda payload, status=200, **_: sent.append((status, payload))

        with (
            mock.patch.object(app.kb, "load_data", return_value={"reflections": [latest]}),
            mock.patch.object(app.kb, "reflection_readiness", return_value={
                "can_generate": True,
                "unchanged": True,
                "description": "没有新变化",
            }),
            mock.patch.object(app, "make_client") as make_client,
        ):
            handler._handle_reflect({"id": 7}, is_owner=True)

        make_client.assert_not_called()
        self.assertEqual(sent[0][0], 200)
        self.assertTrue(sent[0][1]["existing"])
        self.assertEqual(sent[0][1]["date"], "2026-07-20")


if __name__ == "__main__":
    unittest.main()
