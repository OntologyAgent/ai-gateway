import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { LOGO_COLORS, LOGO_COLOR_RE, LOGO_GLYPHS, ProviderLogo } from "@/components/app/ProviderLogo";
import { CREDENTIAL_TEXT, credentialDetail, type CredentialState } from "@/lib/providers";
import type { Preset } from "@/lib/presets";
import { cn } from "@/lib/utils";
import type { Provider } from "@/lib/changes";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";

/** 编辑接入方（M2.1）：能改展示名、模板类型、图标、品牌色、官网、取 key 链接、排序、启停与密钥；
 *  编号建好后不可改——换编号等于换一台机器，建议新建。 */
export function ProviderEditSheet({
  open,
  onOpenChange,
  provider,
  presets,
  credentialState,
  credentialDiagnostic,
  onSecret,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  provider: Provider | null;
  presets: Preset[];
  credentialState: CredentialState;
  credentialDiagnostic?: string;
  onSecret: () => void;
  onSubmit: (ops: Record<string, unknown>[], form?: { kind: string; values: Record<string, unknown> }) => void;
}) {
  const [name, setName] = useState("");
  const [type, setType] = useState("");
  const [logo, setLogo] = useState("");
  const [logoColor, setLogoColor] = useState("");
  const [website, setWebsite] = useState("");
  const [apiKeyUrl, setApiKeyUrl] = useState("");
  const [sortOrder, setSortOrder] = useState("");
  const [enabled, setEnabled] = useState("1");
  const [fieldErrors, setFieldErrors] = useState<{ name?: string; type?: string; logo?: string; logoColor?: string; sort?: string; website?: string; apiKeyUrl?: string }>({});
  const [spec, setSpec] = useState<FormSpec | null>(null);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    fetchFormSpec("provider_upsert")
      .then((result) => {
        if (alive) setSpec(result);
      })
      .catch(() => {
        if (alive) setSpec(null);
      });
    return () => {
      alive = false;
    };
  }, [open]);

  const specField = (name: string) => spec?.fields.find((field) => field.name === name);
  const labelOf = (name: string, fallback: string) => specField(name)?.label ?? fallback;
  const requiredOf = (name: string, fallback: boolean) => specField(name)?.required ?? fallback;

  const initialValues = useMemo(
    () =>
      provider
        ? {
            name: provider.name,
            type: provider.type ?? "",
            logo: provider.logo ?? "",
            logoColor: provider.logo_color ?? "",
            website: provider.website ?? "",
            apiKeyUrl: provider.api_key_url ?? "",
            sortOrder: provider.sort_order === null || provider.sort_order === undefined ? "" : String(provider.sort_order),
            enabled: provider.enabled ? "1" : "0",
          }
        : null,
    [provider],
  );

  useEffect(() => {
    if (!open || !initialValues) return;
    setFieldErrors({});
    setName(initialValues.name);
    setType(initialValues.type);
    setLogo(initialValues.logo);
    setLogoColor(initialValues.logoColor);
    setWebsite(initialValues.website);
    setApiKeyUrl(initialValues.apiKeyUrl);
    setSortOrder(initialValues.sortOrder);
    setEnabled(initialValues.enabled);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { name, type, logo, logoColor, website, apiKeyUrl, sortOrder, enabled });

  if (!provider) return null;

  const validColor = logoColor && LOGO_COLOR_RE.test(logoColor) ? logoColor : "";

  const submit = async () => {
    const color = logoColor.trim();
    const values: Record<string, unknown> = {
      id: provider.id,
      name: name.trim(),
      enabled: enabled === "1" ? "true" : "false",
      logo,
      logo_color: color,
      type: type.trim(),
      website: website.trim(),
      api_key_url: apiKeyUrl.trim(),
      sort_order: sortOrder.trim(),
    };
    const checked = await validateForm("provider_upsert", values);
    if (!checked.ok) {
      const mapped = formErrorMap(checked.errors);
      setFieldErrors({
        name: mapped.name,
        type: mapped.type,
        logo: mapped.logo,
        logoColor: mapped.logo_color,
        sort: mapped.sort_order,
        website: mapped.website,
        apiKeyUrl: mapped.api_key_url,
      });
      return;
    }
    setFieldErrors({});
    // 整行替换：不带就是清空。所以这里要把库里的现值原样带回去（包括类型与老的环境变量名）。
    const op: Record<string, unknown> = {
      op: "provider.upsert",
      id: provider.id,
      name: name.trim(),
      credential_ref: provider.credential_ref,
      enabled: enabled === "1",
    };
    if (logo) op.logo = logo;
    if (color) op.logo_color = color;
    if (type.trim()) op.type = type.trim();
    if (website.trim()) op.website = website.trim();
    if (apiKeyUrl.trim()) op.api_key_url = apiKeyUrl.trim();
    if (sortOrder.trim()) op.sort_order = Number(sortOrder);
    onSubmit([op], { kind: "provider_upsert", values });
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">编辑接入方 {provider.name}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            编号建好后不可改；模板类型可改，填模板键（如 deepseek）或 custom。换厂商等于换一台机器，建议新建一个再接。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <div className="grid grid-cols-2 gap-3">
            <FormField id="pv-id" label={labelOf("id", "接入方编号")}>
              <Input
                id="pv-id"
                value={provider.id}
                disabled
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="pv-type" label={labelOf("type", "模板类型")} error={fieldErrors.type}>
              <Input
                id="pv-type"
                value={type}
                onChange={(e) => setType(e.target.value)}
                list="pv-type-options"
                placeholder="custom 或模板键，如 deepseek"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
              <datalist id="pv-type-options">
                <option value="custom" />
                {presets.map((preset) => (
                  <option key={preset.preset_id} value={preset.preset_id}>
                    {preset.name}
                  </option>
                ))}
              </datalist>
            </FormField>
          </div>

          <FormField id="pv-name" label={labelOf("name", "展示名")} required={requiredOf("name", true)} error={fieldErrors.name}>
            <Input
              id="pv-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>

          <div className="space-y-1.5">
            <Label htmlFor="pv-logo" className="text-[length:var(--text-table)] text-ink-2">图标</Label>
            <div className="grid grid-cols-6 gap-1.5">
              <button
                type="button"
                aria-label="自动"
                aria-pressed={logo === ""}
                onClick={() => setLogo("")}
                className={cn("grid size-8 place-items-center rounded-md border transition", logo === "" ? "border-primary bg-primary/8" : "border-border bg-white/70 hover:bg-white")}
              >
                <ProviderLogo logo={null} name={name || "A"} logoColor={validColor} />
              </button>
              {LOGO_GLYPHS.map((glyph) => (
                <button
                  key={glyph.name}
                  type="button"
                  title={glyph.label}
                  aria-label={glyph.label}
                  aria-pressed={logo === glyph.name}
                  onClick={() => setLogo(glyph.name)}
                  className={cn(
                    "grid size-8 place-items-center rounded-md border transition",
                    logo === glyph.name ? "border-primary bg-primary/8" : "border-border bg-white/70 hover:bg-white",
                  )}
                >
                  <ProviderLogo logo={glyph.name} name={name} logoColor={validColor} />
                </button>
              ))}
            </div>
            <Input
              id="pv-logo"
              value={logo}
              onChange={(e) => setLogo(e.target.value.trim())}
              placeholder="也可以手填图标名，如 sparkles"
              maxLength={64}
              spellCheck={false}
              aria-invalid={fieldErrors.logo ? true : undefined}
              aria-describedby={fieldErrors.logo ? "pv-logo-error" : undefined}
              className="h-8 w-[200px] rounded-ctl font-mono text-[length:var(--text-control)]"
            />
            {fieldErrors.logo ? (
              <p id="pv-logo-error" role="alert" className="text-[length:var(--text-caption)] text-destructive">
                {fieldErrors.logo}
              </p>
            ) : null}
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="pv-color" className="text-[length:var(--text-table)] text-ink-2">
              品牌色
            </Label>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                aria-label="不设品牌色"
                aria-pressed={logoColor === ""}
                onClick={() => setLogoColor("")}
                className={cn(
                  "grid size-5 place-items-center rounded-full border bg-white/70 transition",
                  logoColor === "" ? "border-primary ring-2 ring-primary/25" : "border-border hover:scale-110",
                )}
              >
                <span className="h-px w-2.5 rotate-45 bg-faint" />
              </button>
              {LOGO_COLORS.map((color) => (
                <button
                  key={color}
                  type="button"
                  title={color}
                  aria-label={color}
                  aria-pressed={logoColor.toLowerCase() === color}
                  onClick={() => setLogoColor(color)}
                  className={cn(
                    "size-5 rounded-full border border-white/70 transition",
                    logoColor.toLowerCase() === color ? "ring-2 ring-primary/40 ring-offset-1" : "hover:scale-110",
                  )}
                  style={{ backgroundColor: color }}
                />
              ))}
            </div>
            <Input
              id="pv-color"
              value={logoColor}
              onChange={(e) => setLogoColor(e.target.value)}
              placeholder="也可以手填，如 #4d6bfe"
              maxLength={7}
              spellCheck={false}
              aria-invalid={fieldErrors.logoColor ? true : undefined}
              aria-describedby={fieldErrors.logoColor ? "pv-color-error" : undefined}
              className="h-8 w-[200px] rounded-ctl font-mono text-[length:var(--text-control)]"
            />
            {fieldErrors.logoColor ? (
              <p id="pv-color-error" role="alert" className="text-[length:var(--text-caption)] text-destructive">
                {fieldErrors.logoColor}
              </p>
            ) : null}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="pv-site" label={labelOf("website", "官网")} error={fieldErrors.website}>
              <Input
                id="pv-site"
                value={website}
                onChange={(e) => setWebsite(e.target.value)}
                placeholder="可选"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="pv-key-url" label={labelOf("api_key_url", "去取密钥的地址")} error={fieldErrors.apiKeyUrl}>
              <Input
                id="pv-key-url"
                value={apiKeyUrl}
                onChange={(e) => setApiKeyUrl(e.target.value)}
                placeholder="可选"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="pv-sort" label={labelOf("sort_order", "排序")} error={fieldErrors.sort}>
              <Input
                id="pv-sort"
                value={sortOrder}
                onChange={(e) => setSortOrder(e.target.value)}
                inputMode="numeric"
                placeholder="留空按名称"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="pv-enabled" label="状态">
              <Select value={enabled} onValueChange={setEnabled}>
                <SelectTrigger id="pv-enabled" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="1" className="text-[length:var(--text-control)]">启用</SelectItem>
                  <SelectItem value="0" className="text-[length:var(--text-control)]">停用</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <div className="space-y-1.5 rounded-ctl border border-border bg-white/70 px-3 py-2.5">
            <div className="flex items-center justify-between">
              <Label className="text-[length:var(--text-table)] text-ink-2">密钥</Label>
              <Button variant="ghost" className="h-6 px-1.5 text-[length:var(--text-table)] text-primary" onClick={onSecret}>
                {credentialState === "missing" ? "录入密钥" : "换密钥"}
              </Button>
            </div>
            <p className="text-[length:var(--text-table)] text-ink-2">
              <span className={credentialState === "missing" ? "text-warn" : ""}>{CREDENTIAL_TEXT[credentialState]}</span>
              <span className="ml-1.5 text-faint">{credentialDetail(provider, credentialState, credentialDiagnostic)}</span>
            </p>
            <p className="text-[length:var(--text-caption)] text-faint">密钥不在这张表单里改：换钥单独走一条变更，成功即落库并重载。</p>
          </div>

        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={() => void submit()}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
