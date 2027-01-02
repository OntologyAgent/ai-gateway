import test from "node:test";
import assert from "node:assert/strict";

import {
  ITEM_ID_RE,
  RFC3339_SECONDS_RE,
  MAX_NOTE_CHARS,
  MAX_JSON_BYTES,
  checkEffectiveRange,
  noteLengthError,
  parseJsonObjectField,
} from "../src/lib/formValidation.ts";
import { utcStamp, utcStampOrDash } from "../src/lib/time.ts";

import "../tests/frontend/money.test.mjs";
import "../tests/frontend/unsavedChanges.test.mjs";
import "../tests/frontend/dateTimePicker.test.mjs";
import "../tests/frontend/identity.test.mjs";
import "../tests/frontend/quotaForm.test.mjs";
import "../tests/frontend/quotaDisplay.test.mjs";
import "../tests/frontend/catalog.test.mjs";
import "../tests/frontend/batch.test.mjs";
import "../tests/frontend/impact.test.mjs";
import "../tests/frontend/modelGroupImpact.test.mjs";
import "../tests/frontend/playgroundProtocols.test.mjs";
import "./../tests/frontend/playgroundHandoff.test.mjs";
import "./../tests/frontend/playgroundTrace.test.mjs";
import "../tests/frontend/tabsUsage.test.mjs";
import "../tests/frontend/pricingLookup.test.mjs";
import "../tests/frontend/providerModelSync.test.mjs";
import "../tests/frontend/onboarding.test.mjs";
import "../tests/frontend/invitations.test.mjs";
import "../tests/frontend/invitationRetry543.test.mjs";
import "../tests/frontend/sso.test.mjs";
import "../tests/frontend/providerBalance.test.mjs";
import "../tests/frontend/presets.test.mjs";
import "../tests/frontend/providerWizardTabs.test.mjs";
import "../tests/frontend/subscriptions.test.mjs";
import "../tests/frontend/uiTypography.test.mjs";
import "../tests/frontend/uiColorTokens.test.mjs";
import "../tests/frontend/uiRadii.test.mjs";
import "../tests/frontend/uiA11yRules.test.mjs";
import "../tests/frontend/a2ui.test.mjs";
import "../tests/frontend/a2uiTruncationDiagnostics.test.mjs";
import "../tests/frontend/trackingChat.test.mjs";
import "../tests/frontend/chatFormOps.test.mjs";
import "../tests/frontend/chatWriteBoundary.test.mjs";
import "../tests/frontend/chatConfigForms.test.mjs";
import "../tests/frontend/providerCredentialForm.test.mjs";
import "../tests/frontend/providerCredentialDiagnostics.test.mjs";
import "../tests/frontend/providerIconColor.test.mjs";
import "../tests/frontend/providerWizardFlow.test.mjs";
import "../tests/frontend/providerDisplayFields.test.mjs";
import "../tests/frontend/chatErrorClosing.test.mjs";
import "../tests/frontend/gatewayVersion.test.mjs";
import "../tests/frontend/gatewayProxyError.test.mjs";
import "../tests/frontend/systemInfo.test.mjs";
import "../tests/frontend/pendingNotice.test.mjs";
import "../tests/frontend/systemSchema.test.mjs";
import "../tests/frontend/emptyEndpointsReload.test.mjs";
import "../tests/frontend/providerModelManage.test.mjs";
import "../tests/frontend/formChatParity.test.mjs";
import "../tests/frontend/kimiSubscriptionModels.test.mjs";
import "../tests/frontend/kimiMinimaxSubscriptionQuota.test.mjs";
import "../tests/frontend/chatStreamStop.test.mjs";
import "../tests/frontend/chatAlertsUsageEvents.test.mjs";
import "../tests/frontend/chatLogs.test.mjs";
import "../tests/frontend/unifiedWriteConfirm.test.mjs";
import "../tests/frontend/accountBackupDualLine.test.mjs";
import "../tests/frontend/identityKeyWriteForms.test.mjs";
import "../tests/frontend/keyOwnershipSigning.test.mjs";
import "../tests/frontend/userDirectoryTimeline.test.mjs";
import "../tests/frontend/teamMember141.test.mjs";
import "../tests/frontend/keyIssueOnce.test.mjs";
import "../tests/frontend/dualLineWriteCoverage.test.mjs";
import "../tests/frontend/keyDictionaryRefs.test.mjs";
import "../tests/frontend/chatReadToolsCoverage.test.mjs";
import "../tests/frontend/usageEventObservability.test.mjs";
import "../tests/frontend/defaultAttribution.test.mjs";
import "../tests/frontend/confirmCard.test.mjs";
import "../tests/frontend/changePlanImpact.test.mjs";
import "../tests/frontend/orgDisableImpact.test.mjs";
import "../tests/frontend/keyReplayNoReissue.test.mjs";
import "../tests/frontend/multiSegmentConfirm.test.mjs";
import "../tests/frontend/chatSessionNotice.test.mjs";
import "../tests/frontend/overviewMetrics.test.mjs";
import "../tests/frontend/healthRollingSummary.test.mjs";
import "../tests/frontend/usageTimezoneAutoRebuild.test.mjs";
import "../tests/frontend/governanceReauth.test.mjs";
import "../tests/frontend/mcpGovernance.test.mjs";
import "../tests/frontend/endpointBasics.test.mjs";
import "../tests/frontend/routePreviewDualLine.test.mjs";
import "../tests/frontend/routingPolicyDualLine.test.mjs";
import "../tests/frontend/routesOrder.test.mjs";
import "../tests/frontend/endpointProbe.test.mjs";
import "../tests/frontend/pulsoIconMigration.test.mjs";
import "../tests/frontend/scriptSyntax.test.mjs";
import "../tests/frontend/endpointControls.test.mjs";
import "../tests/frontend/endpointCapability.test.mjs";
import "../tests/frontend/userLifecycle137.test.mjs";
import "../tests/frontend/orgWrite199.test.mjs";
import "../tests/frontend/agentRegistry146.test.mjs";
import "../tests/frontend/orgBudget140.test.mjs";
import "../tests/frontend/orgCostCenter92.test.mjs";
import "../tests/frontend/keyExpiry.test.mjs";
import "../tests/frontend/keyAllowedModels.test.mjs";
import "../tests/frontend/keyExpiryEdit210.test.mjs";
import "../tests/frontend/keyRotation.test.mjs";
import "../tests/frontend/dictionaryMaintenance.test.mjs";
import "../tests/frontend/singleKeyRevoke.test.mjs";
import "../tests/frontend/batchKeyRevoke251.test.mjs";
import "../tests/frontend/keyBlock270.test.mjs";
import "../tests/frontend/projectMaintenance143.test.mjs";
import "../tests/frontend/keyBudget145.test.mjs";
import "../tests/frontend/timeAssumptions.test.mjs";
import "../tests/frontend/userAuthActions138.test.mjs";
import "../tests/frontend/keyOwnership144.test.mjs";
import "../tests/frontend/orgAdminProtection.test.mjs";
import "../tests/frontend/orgAdminScope482.test.mjs";
import "../tests/frontend/scopedKeyIssuance101.test.mjs";
import "../tests/frontend/orgOverview480.test.mjs";
import "../tests/frontend/userOrgAttribution522.test.mjs";
import "../tests/frontend/teamDirectory483.test.mjs";
import "../tests/frontend/teamLifecycle484.test.mjs";
import "../tests/frontend/usageIdentityAttribution.test.mjs";
import "../tests/frontend/orgDelete481.test.mjs";
import "../tests/frontend/teamMemberBudget485.test.mjs";
import "../tests/frontend/identityChain281.test.mjs";
import "../tests/frontend/userTeamAttribution521.test.mjs";
import "../tests/frontend/keyStatus250.test.mjs";
import "../tests/frontend/keysStaleResponse545.test.mjs";
import "../tests/frontend/oxlintSetState514.test.mjs";

test("编号与时间正则的边界", () => {
  assert.equal(ITEM_ID_RE.test("abc-123_x"), true);
  assert.equal(ITEM_ID_RE.test("ABC"), false);
  assert.equal(ITEM_ID_RE.test("a b"), false);
  assert.equal(ITEM_ID_RE.test("a".repeat(64)), true);
  assert.equal(ITEM_ID_RE.test("a".repeat(65)), false);
  assert.equal(RFC3339_SECONDS_RE.test("2027-01-01T00:00:00+08:00"), true);
  assert.equal(RFC3339_SECONDS_RE.test("2027-01-01T00:00:00Z"), true);
  assert.equal(RFC3339_SECONDS_RE.test("2027-01-01T00:00:00.123Z"), false);
  assert.equal(RFC3339_SECONDS_RE.test("2027-01-01T00:00:00"), false);
  assert.equal(RFC3339_SECONDS_RE.test("2027-01-01"), false);
  assert.equal(MAX_NOTE_CHARS, 256);
  assert.equal(MAX_JSON_BYTES, 65536);
});

test("checkEffectiveRange：合法区间去空白返回空错误", () => {
  const result = checkEffectiveRange(" 2027-01-01T00:00:00+08:00 ", " 2027-01-02T00:00:00+08:00 ");
  assert.equal(result.from, "2027-01-01T00:00:00+08:00");
  assert.equal(result.to, "2027-01-02T00:00:00+08:00");
  assert.deepEqual(result.errors, {});
});

test("checkEffectiveRange：生效起必选/格式/合法时间", () => {
  assert.equal(checkEffectiveRange("", "").errors.effectiveFrom, "请选择生效起");
  assert.equal(
    checkEffectiveRange("2027-01-01", "").errors.effectiveFrom,
    "生效起格式不正确，请重新选择",
  );
  assert.equal(checkEffectiveRange("2027-13-01T00:00:00Z", "").errors.effectiveFrom, "生效起不是合法时间");
});

test("checkEffectiveRange：生效止可空、格式、合法时间与晚于生效起", () => {
  assert.deepEqual(checkEffectiveRange("2027-01-01T00:00:00Z", "").errors, {});
  assert.equal(
    checkEffectiveRange("2027-01-01T00:00:00Z", "2027-01-02").errors.effectiveTo,
    "生效止格式不正确，请重新选择；留空表示长期有效",
  );
  assert.equal(
    checkEffectiveRange("2027-01-01T00:00:00Z", "2027-13-01T00:00:00Z").errors.effectiveTo,
    "生效止不是合法时间",
  );
  assert.equal(
    checkEffectiveRange("2027-01-01T00:00:00+08:00", "2026-12-31T16:00:00Z").errors.effectiveTo,
    "生效止必须晚于生效起",
  );
  const invalidFrom = checkEffectiveRange("2027-01-01", "2027-01-02T00:00:00Z");
  assert.ok(invalidFrom.errors.effectiveFrom);
  assert.equal(invalidFrom.errors.effectiveTo, undefined);
});

test("noteLengthError：按字符数算、先 trim、256 边界", () => {
  assert.equal(noteLengthError(""), undefined);
  assert.equal(noteLengthError("a".repeat(256)), undefined);
  assert.equal(noteLengthError("  " + "a".repeat(256) + "  "), undefined);
  assert.equal(noteLengthError("a".repeat(257)), "变更说明最长 256 个字");
  assert.equal(noteLengthError("😀".repeat(256)), undefined);
  assert.equal(noteLengthError("😀".repeat(257)), "变更说明最长 256 个字");
});

test("parseJsonObjectField：空文本按空对象，合法对象返回 value", () => {
  assert.deepEqual(parseJsonObjectField("   ", "参数"), { ok: true, value: {} });
  assert.deepEqual(parseJsonObjectField('{"b":2,"a":[1,2]}', "参数"), {
    ok: true,
    value: { b: 2, a: [1, 2] },
  });
});

test("parseJsonObjectField：非法 JSON / 非对象文案", () => {
  assert.deepEqual(parseJsonObjectField("{", "规则"), {
    ok: false,
    error: "规则 不是合法 JSON，请检查括号、引号与逗号",
  });
  for (const raw of ["[]", "null", "\"text\"", "42"]) {
    assert.deepEqual(parseJsonObjectField(raw, "规则"), {
      ok: false,
      error: "规则 必须是 JSON 对象（以 { 开头）",
    });
  }
});

test("parseJsonObjectField：按重序列化后的 UTF-8 字节数卡上限", () => {
  assert.deepEqual(parseJsonObjectField('{"a": 1}', "参数", 7), { ok: true, value: { a: 1 } });
  assert.deepEqual(parseJsonObjectField('{"a": 1}', "参数", 6), {
    ok: false,
    error: "参数 超过上限 6 字节",
  });
  // 序列化后是 {"a":"你"}：ASCII 8 字节 + UTF-8 汉字 3 字节 = 11 字节
  assert.deepEqual(parseJsonObjectField('{"a":"你"}', "参数", 11), { ok: true, value: { a: "你" } });
  assert.deepEqual(parseJsonObjectField('{"a":"你"}', "参数", 10), {
    ok: false,
    error: "参数 超过上限 10 字节",
  });
});

test("utcStamp / utcStampOrDash：UTC 展示与空值占位", () => {
  assert.equal(utcStamp("2026-12-15T08:00:00Z"), "2026-12-15 08:00:00 UTC");
  assert.equal(utcStamp("2026-12-15T08:00:00+08:00"), "2026-12-15 08:00:00+08:00");
  assert.equal(utcStampOrDash("2026-12-15T08:00:00Z"), "2026-12-15 08:00:00 UTC");
  assert.equal(utcStampOrDash(""), "—");
  assert.equal(utcStampOrDash(null), "—");
  assert.equal(utcStampOrDash(undefined), "—");
});
