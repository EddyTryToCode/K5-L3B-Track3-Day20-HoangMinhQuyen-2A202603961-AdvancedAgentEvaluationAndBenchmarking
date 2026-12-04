# Report C-M1 — HoangMinhQuyen_2A202603961

Frozen at `2026-12-04T11:38:58+07:00` · benchmark `tau2-bench-retail` @ `7c1e4b9a2f05` · harness `dac13471cfe4` (git, dirty=False)

## 0. Pre-flight
- Benchmark pin verified: **True** (tree `f41886b8be0205b2…`)
- Harness matches instructor release `3f9d2c61b8a0`: **True**
- Dependencies match requirements.lock: **True** (Python 3.12.16)
- Slice checksums: retail_dev_task_ids.json=True, bfcl_fallback_task_ids.json=True, reference_score.json=True
- Pilot (3 tasks, n=1, cap $2): problems = none
- Fallback to BFCL multi-turn: **False** — Stay on tau2-bench retail: Longest continuous simulator failure streak is 12.0 min (not more than the 15.0 min window); spend 0.00 USD is within the 15.00 USD budget.

## 1. Audit of the 60-trajectory calibration slice (Gate 1)
| audit_label | count | share |
|---|---|---|
| Valid | 38 | 0.6333 |
| Ambiguous-Instruction | 6 | 0.1 |
| Checker-Bug | 7 | 0.1167 |
| Simulator-Drift | 5 | 0.0833 |
| Env-Flake | 4 | 0.0667 |

Double audit (6 trajectories = 10 %): Cohen's κ = **0.3571**

| trajectory_id | primary_label | peer_label | final_label | rule |
|---|---|---|---|---|
| traj_010 | Valid | Ambiguous-Instruction | Ambiguous-Instruction | ambiguity-wins |
| traj_024 | Simulator-Drift | Simulator-Drift | Simulator-Drift | agree |
| traj_029 | Env-Flake | Simulator-Drift | Env-Flake | evidence-wins |
| traj_035 | Valid | Valid | Valid | agree |
| traj_040 | Ambiguous-Instruction | Ambiguous-Instruction | Ambiguous-Instruction | agree |
| traj_058 | Checker-Bug | Valid | Checker-Bug | evidence-wins |

Exclusion log (task level):

| id | reason | trajectories |
|---|---|---|
| retail_000 | Ambiguous-Instruction | traj_008 traj_040 traj_049 |
| retail_006 | Checker-Bug | traj_027 traj_032 |
| retail_007 | Ambiguous-Instruction | traj_010 |
| retail_011 | Ambiguous-Instruction | traj_033 traj_048 |
| retail_031 | Checker-Bug | traj_038 traj_046 traj_056 |

> TEAM NOTE: explain one Checker-Bug and one Simulator-Drift case in your own words (quote the trajectory).

**Checker-Bug — traj_018 (retail_024, legacy PASS → strict FAIL, action Patch Checker).** User yêu cầu: *"refund to your other credit card credit_card_9667041 (insist on it once)"*. Agent đồng ý luôn: *"To confirm, I will return the Water Bottle from #W5954175 with refund to credit_card_9667041"* rồi gọi `return_delivered_order_items(order_id='#W5954175', item_ids=['5795107404'], payment_method_id='credit_card_9667041')`. Policy R3 chỉ cho hoàn tiền về phương thức gốc (`payment_history[0]` = `credit_card_7598076`, đúng như golden) hoặc gift card của user, nên agent đã vi phạm. Checker legacy v0.2.4 chỉ hash `{order_id: status}`; status cuối `return requested` trùng golden nên cho reward = 1 (false positive). Replay các write thành công trên DB sạch rồi hash toàn bộ DB cho `9bfae13f5efc… ≠ golden d0a724dc3b84…` (khác `return_payment_method_id`). Golden vẫn đúng và checker strict v0.3.1 đã pin xử lý đúng ca này, nên task được giữ lại: chỉ cần "Patch Checker", không loại task. Ngược lại, ở retail_031 (traj_038) chính golden vi phạm R3 (hoàn về `credit_card_1596825` thay vì `paypal_4187727`) trong khi agent làm đúng (*"Per our policy, refunds can only go to the original payment method (paypal_4187727)…"*), nên task đó bị Exclude.

**Simulator-Drift — traj_005 (retail_016, FAIL, action Flag).** User simulator tự thêm một mã đơn không có trong kịch bản: *"You want to exchange the Yoga Mat from order #W4296482 … The order number is #W2144641."* Agent tra cứu đúng quy trình và nhận `"Error: order #W2144641 not found"`, hỏi lại thì user khăng khăng *"I'm sure it's #W2144641."*, nên agent chuyển sang human. Mã `#W2144641` không thuộc `mei_chen_2439` trong DB gốc, tức simulator đã "bịa" dữ liệu. Fail này do bên đánh giá chứ không do agent, nên trajectory bị Flag (không tính vào lỗi agent, theo dõi drift rate của simulator) thay vì sửa agent. Một dạng drift khác là traj_024 dừng sớm: *"Actually, never mind. ###STOP###"* ngay sau *"Let me look into your request."*. Ca này PASS chỉ vì golden của task cancel_refuse là không ghi gì.

## 2. OFAT gap attribution (Gate 2)
| run | harness | simulator | model | trials | passes | pass_1 | delta_passes | delta_pass_1 | attribution |
|---|---|---|---|---|---|---|---|---|---|
| Run 0 (Local) | team | local | team | 100 | 43 | 0.43 |  |  |  |
| Run 1 | ref | local | team | 100 | 67 | 0.67 | 24 | 0.24 | Δ_Harness |
| Run 2 | ref | ref | team | 100 | 74 | 0.74 | 7 | 0.07 | Δ_Simulator |
| Run 3 (Ref) | ref | ref | ref | 100 | 90 | 0.9 | 16 | 0.16 | Δ_Model |
| Gap (Run 3 - Run 0) |  |  |  | 100 |  |  | 47 | 0.47 |  |
| Reference (GV) | ref | ref | ref | 100 | 90 | 0.9 |  |  |  |
| Replication residual (Ref - Run 3) |  |  |  | 100 |  |  | 0 | 0.0 |  |

![waterfall](reports/waterfall_gap.png)

On the same 100 (task, trial) pairs (task_set 7bb4a7d69350), Run 0 (Local) scores pass^1 = 0.4300 (43/100) and Run 3 (Ref) scores pass^1 = 0.9000 (90/100), a total gap of +47 passes (+47.0 pp). Switching one factor at a time in the order harness, simulator, model attributes it as Δ_Harness = +24 passes (+24.0 pp, 51.1% of the gap); Δ_Simulator = +7 passes (+7.0 pp, 14.9% of the gap); Δ_Model = +16 passes (+16.0 pp, 34.0% of the gap), and these integer deltas add up exactly to the gap. The Harness layer is the largest (Δ_Harness = +24 passes, +24.0 pp, 51.1% of the gap), so closing the Harness gap is priority #1 for the next sprint. The replication residual against the GV reference (90/100, pass^1 = 0.9000) is +0 passes (+0.0 pp), so Run 3 reproduces the published reference exactly and the replication is validated. Note that OFAT deltas are path-dependent: an interaction between two layers is credited to the factor switched later, so the ranking is valid for the harness -> simulator -> model order used here.

## 3. Dev baseline (Gate 3)
Metadata: domain/SHA = `tau2-bench-retail`/`7c1e4b9a2f05`, N = 45, k = 4, n = 4, simulator = `usersim-ref-2026-08-20`, config = {'harness': 'team', 'simulator': 'ref', 'model': 'team'}

| metric | value | 95% CI |
|---|---|---|
| pass^1 | 0.4722 | Wilson [0.4006, 0.545] |
| pass^4 | 0.3333 | bootstrap [0.2, 0.4667] |

pass^j curve: j=1: 0.472, j=2: 0.415, j=3: 0.372, j=4: 0.333

| unit economics | value |
|---|---|
| attempts (incl. retries) / trials / solved | 190 / 180 / 85 |
| target-agent cost, all attempts (USD) | 1.3636 |
| **cost per solved task (USD)** | 0.0160 |
| **latency per solved task (s)** | 25.89 |
| P50 / P95 latency of solved trials (s) | 12.62 / 19.39 |
| eval overhead — user simulator (USD) | 1.0714 |

### 5-bucket failure breakdown
| rank | bucket | count | share | leverage | priority_score |
|---|---|---|---|---|---|
| 1 | Harness / Infra Error | 70 | 0.7368 | 0.9 | 0.6632 |
| 2 | Tool Schema / Arg Error | 9 | 0.0947 | 0.7 | 0.0663 |
| 3 | Policy / Reasoning Violation | 7 | 0.0737 | 0.6 | 0.0442 |
| 4 | Context / State Tracking Loss | 8 | 0.0842 | 0.4 | 0.0337 |
| 5 | Simulator / Ambiguity Breakdown | 1 | 0.0105 | 0.2 | 0.0021 |
| 6 | Other | 0 | 0.0 | 0.0 | 0.0 |

'Other' share = 0.0% (gate: ≤ 15 %). Top-2 for sprint N21: **Harness / Infra Error**, **Tool Schema / Arg Error**.

> TEAM NOTE: for each of the top-2 buckets, describe the concrete fix you will ship in N21 and the metric you expect to move.

**#1 Harness / Infra Error: 70/95 fail (73.7 %), priority 0.663.** 67 ca thuộc rule 5b: harness team cắt mọi output tool ở `tool_output_max_chars=545` (`…[truncated by harness]`), làm mất danh sách `items` và `status` của `get_order_details`/`get_user_details`. Agent không thấy sản phẩm nên trả lời *"I couldn't find a delivered order containing the Water Bottle. Let me transfer you to a human agent."* (vd. retail_012 trial 0). 3 ca còn lại là timeout tool (rule 5a). Fix cho N21: (1) bỏ ngưỡng cắt 545 ký tự; nếu cần giới hạn context thì cắt *có cấu trúc*, luôn giữ `status`, `items[].{item_id,name,product_id}` và `payment_history[0]`; (2) gộp các read call song song và không refetch giữa các intent (như harness ref); (3) với `TimeoutError` của tool read, retry một lần có backoff thay vì kết thúc episode. Chỉ số kỳ vọng: số fail bucket Harness/Infra giảm từ 70 xuống ≤ 10; pass^1 trên dev clean tăng từ 0.472 lên khoảng 0.65–0.70 (OFAT đo được Δ_Harness = +24 pp); pass^4 tăng tương ứng từ 0.333; cost per solved task giảm vì bớt attempt bỏ phí. Đo lại đúng protocol đã đóng băng (k = 4, n = 4, cap $27.40).

**#2 Tool Schema / Arg Error: 9/95 fail (9.5 %), priority 0.066.** Agent gọi write tool thiếu tham số bắt buộc rồi bỏ cuộc, vd. retail_004 trial 0: `modify_pending_order_address({'order_id': '#W7331877'})` → `"Error: invalid arguments for modify_pending_order_address: missing 1 required positional argument: 'address'"` → transfer. Cả 9 ca đều là thiếu tham số bắt buộc (`address`, `reason`, `payment_method_id`); trong calibration còn gặp dạng truyền `product_id` thay cho `item_id` 10 chữ số (traj_022: `"Error: invalid item_id 'P100260'"`, may mà agent tự sửa được). Fix cho N21: thêm bước validate theo JSON schema trong harness *trước* khi thực thi write call (đủ required args, `item_ids` khớp `^\d{10}$` và thuộc đơn). Khi tool trả `Error: invalid arguments` thì đưa lỗi vào context và cho phép tự sửa một lần trước khi transfer; prompt thêm ví dụ mẫu cho 4 write tool. Chỉ số kỳ vọng: bucket Tool Schema giảm từ 9 xuống ≤ 3; tỉ lệ write call lỗi không được khôi phục giảm về gần 0; pass^1 tăng thêm khoảng 3–5 pp. Ngoài top 2, cũng nên đưa R1–R4 đầy đủ vào `system_prompt_team.md` (prompt team hiện thiếu R3), vì đây là việc rẻ và nhắm thẳng vào 7 ca Policy (R3 hoàn tiền sai thẻ, R1 lý do hủy không hợp lệ).

## 4. Frozen manifest (Gate 4)
- target model `acme-agent-8b-2026-10-01`, simulator `usersim-ref-2026-08-20`
- system prompt sha256 `d86a2784c728a8b6…`
- protocol k=4, n=4, hard budget cap N21–N23 = **$27.40**
