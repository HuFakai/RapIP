import { useState } from "react";
import { type BindingData, useQuery } from "@/lib/api";
import { date } from "@/lib/utils";
import { operation } from "@/lib/v2";
import { Button } from "../ui/button";
import { Dialog } from "../ui/dialog";
import { AccountLabel, ErrorMessage } from "./Common";

type Candidate = {
  id: string;
  ip: string;
  country: string;
  account_id: string;
};
type Preview = {
  binding: BindingData;
  old_ip: string;
  removed_at: number;
  group_name: string;
  policy?: Record<string, unknown>;
  candidates: Candidate[];
  transfer_candidates: Candidate[];
};

export function RecoveryDialog({
  item,
  close,
  notify,
}: {
  item: BindingData;
  close: () => void;
  notify: (message: string) => void;
}) {
  const path = `/bindings/${item.id}/recovery`;
  const query = useQuery<Preview>(path);
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const data = query.data;
  const transfer = !!data && !data.candidates.length;
  const candidates = transfer ? data?.transfer_candidates : data?.candidates;
  async function confirm() {
    if (!data || !candidates?.some((n) => n.id === selected)) return;
    setBusy(true);
    setError("");
    try {
      const result = await operation(path, {
        expected_generation: data.binding.generation,
        node_id: selected,
        transfer,
      });
      if (transfer) {
        notify(
          result.state === "FRESH"
            ? "质量准入通过，可确认恢复工位"
            : `候选已移入分组，${result.reason || "等待合格出口"}`,
        );
        setSelected("");
        await query.refresh();
      } else {
        notify("出口已恢复，原 worker 和 session 可继续使用");
        close();
      }
    } catch (err) {
      setError((err as Error).message);
      await query.refresh();
    } finally {
      setBusy(false);
    }
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) close();
      }}
      title={`恢复工位 ${item.worker ?? "匿名"} 的出口`}
      description="保留原 session，使用现有库存，Webshare 换号 0 次。"
    >
      <ErrorMessage message={error || query.error} />
      {query.isLoading && <p role="status">正在读取库存…</p>}
      {data && (
        <div className="form-stack">
          <dl>
            <dt>原出口</dt>
            <dd className="mono">{data.old_ip}</dd>
            <dt>确认移除时间</dt>
            <dd>{date(data.removed_at)}</dd>
            <dt>分组 / session</dt>
            <dd>
              {data.group_name} / <code>{data.binding.session}</code>
            </dd>
          </dl>
          {transfer && (
            <details className="quality-advanced">
              <summary>查看本组准入规则</summary>
              <pre>{JSON.stringify(data.policy, null, 2)}</pre>
            </details>
          )}
          <fieldset className="form-stack" disabled={busy}>
            <legend>
              {transfer ? "默认组可移入" : "同组可用出口"}（
              {candidates?.length ?? 0}）
            </legend>
            {candidates?.map((n) => (
              <label className="ops-check" key={n.id}>
                <input
                  type="radio"
                  name="recovery-node"
                  checked={selected === n.id}
                  onChange={() => setSelected(n.id)}
                />
                <code>{n.ip}</code> {n.country || "—"} ·{" "}
                <AccountLabel id={n.account_id} />
              </label>
            ))}
          </fieldset>
          {!candidates?.length && (
            <p className="ops-warning">没有符合国家条件且可用的候选出口。</p>
          )}
          {transfer && !!candidates?.length && (
            <p className="field-help">
              获准移入后先进行质量检查，再确认绑定。检测未通过时出口留在本组隔离。
            </p>
          )}
          <Button
            disabled={busy || !candidates?.some((n) => n.id === selected)}
            onClick={() => void confirm()}
          >
            {busy
              ? "处理中…"
              : transfer
                ? "确认移入并检查质量"
                : "确认恢复出口"}
          </Button>
        </div>
      )}
    </Dialog>
  );
}
