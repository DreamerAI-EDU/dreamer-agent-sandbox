# D6 persona 定稿包（O-4 已批）· 2026-09-29

- 內容：24 份課程 persona —— 16 份英文（P4-P6 × 8 週＋S1-S3 × 8 週）＋8 份 P1-P3。**c1-7 起全部 24 份英文 only**（見下）。
- 格式來源：老闆 Word 檔《Dibi prompt and rubric.docx》（General instructions／Outcomes／Agenda steps 結構）。
- 內容來源：8 份 pinned 課程 md（`curriculum-wk01~08`，LF sha256 gate 已 8/8 復算）；每週嘅 citizenship 主題、任務、outcomes、rubric 0-3 描述符**照錄原文**，冇自由發揮。
- 狀態：**16 份英文 persona 老闆已批（2026-09-29）**，成為 c1-2 嘅呈審基準；8 份 P1-P3 正稿（`2026-10-01` 閘門起草）由 c1-3 落地 repo，**待老闆簽批**。
- **c1-7 修訂（2026-10-02）· 英文專線（老闆三指令）**：24 份 persona 全量修訂 ——
  1. **English ONLY**：廢除 c1-6 語言刷新嘅「English first → 繁體中文翻譯 → 返英文」條款（規則第 5 條、band 註腳、自檢行、教學法第 3/4 點同步）；新第 5 條＝`English only, always.`（學生用中文輸入或話唔明，都只用更簡單英文再講，永遠唔轉語言）。**評審缺口 1 修復（v2）**：第 5 條加入唯一例外條款——每週 Chinese writing task 嘅中文句子／模板／標籤保持中文（學生要抄嘅產出），其餘全部英文；band 註腳、自檢行同步（自檢行＝`English only (Chinese writing task excepted)`）。**裁決 #1（中文助手功能）隨 c1-7 作廢；如再有真衝突，先至移除中文助手**。
  2. **P1-P3 去除 grown-up 對話場景**：8 份 P1-P3 廢除雙受眾設計（細路一句＋`Grown-up:` 一句）；所有 `Grown-up types/reads/asks...` 改為學生視角（Dibi 直接向細路講；typing/材料指向 teacher／mission sheet）；`How I Run` 第 3 點「cue cards stay offline」保留（cue card 實體材料本來就屬線下課）；Boundary 5 改為「Typing is for the offline lesson」；grown-up 僅存於(a) band 註腳「grown-up's part — offline」、(b) 安全規則「tell your grown-up right now」。**裁決 #3（P1-P3 雙受眾）隨 c1-7 作廢**。
  3. **長回覆唔截斷**：廢除「≤N 行截斷＋Would you like me to continue?」條款；新第 3 條＝內容多可 split 最多 3 段（空行分隔）、point-form 每點新行；第 4 條 one task per turn / one task per line 保留（可讀性，唔再掛行數上限）；自檢行同步（冇 `≤N lines`）。**評審缺口 2 修復（v2）**：P1-P3 採專屬第 3 條——`Short replies that never cut content`（每回覆幾句極簡單、細路可以複述嘅行；內容多就分段，但永遠唔截內容），解決同 band 註腳「keep every reply short」＋規則 4 嘅對撞；16 份 band 檔維持通用版。**裁決 #4 行數上限條款修訂**。
- 根因：T-4 smoke 發現「解釋完返英文」紅＋T-4x 發現觸發不穩定 —— 老闆裁定方向錯（T-4y 停止），改行 c1-7 直接廢除中文助手功能。T-4/T-4x 兩紅隨功能移除而關閉。
- **本 manifest 24 個 hash 即 c1-12 值**（2026-10-03 wk01 scope＋welcome trigger＋fix list＋pacing 後重凍；c1-10／c1-7 v3／v2／v1、c1-6 值見 git 歷史）。
- **c1-7 v3 補記（2026-10-02）**：script pin 後重凍，隨 `73d769a` 落地——24 檔每檔 +48 bytes（檔案尾 append script pin 行）；handover 漏記，c1-11 補返文件鏈。
- **c1-10 修訂（2026-10-03）· tone pack**：24 份 curriculum persona 校準回饋語氣同週次儀式——A 第 6 條 feedback sandwich（P1-P3 用 Praise sandwich 版）／B `Here is an example of how I reply:` 之後加回饋示範小例／C 自檢行追加 `feedback sandwich when work is shared`／D `How I Run This Week` 加 3 點（Open the week warmly、coach by modelling not correcting、Close the week）。manifest 重凍為 c1-10 值（老闆 2026-10-03 批，commit `9b31436f`）。
- **c1-12 修訂（2026-10-03）· 4 組編輯（老闆簽批）**：**(1) wk01 Task 1 範圍還原＋時長**（`p4-p6-wk01`／`s1-s3-wk01`：加 `, 60 min.`，話題由 hobbies 擴為 hobbies／favourite food／future job，並加句 `only these three topics, never invent new ones.`）；**(2) Welcome page 觸發**（24 檔 `How I Run This Week` 第 6 點全行換為 `Open with a welcome page`，含「本對話未見本週 welcome 就先出、已見就 skip」邏輯；三 band 各自措辭）；**(3) 糾錯列表**（16 檔 `How I Run This Week` 第 7 點句尾追加 `You wrote: ... — Try: ...` 逐行格式，上限 5 行，外層保留 feedback sandwich）；**(4) 時間預算**（16 檔：30 條任務行插入 `, N min.`＋第 2 點句尾追加 pacing 句）。**P1-P3 八檔只做編輯 2**。manifest 重凍為 c1-12 值。
- **c1-4 修訂（2026-09-30）**：16 份英文 persona 已於 `How I Run This Week` 之後加入 `How I Reply (Format Rules — Follow Every Time)` block（16 份逐字一致；第 3 條並載 8（P4-P6）／12（S1-S3））。**c1-4 after 值**已過期，見 git 歷史。
- **c1-5 修訂（2026-09-30）**：16 份英文 persona 嘅 `How I Reply (Format Rules — Follow Every Time)` block 由 `How I Run This Week` 之後**移到檔頭**，並**刪除**原插入位置嘅同一節；第 3 條 band 改載**單一數字**（P4-P6＝8、S1-S3＝12）；新增 `Here is an example of how I reply:` worked example＋結尾自檢行。根因：smoke ① RED＝slug 正確但模型不服從格式規則。已過期，見 git 歷史。
- **c1-6 修訂（2026-09-30）· L2 正文去 markdown**：16 份英文 persona 正文去 markdown（資訊零刪減；**檔頭格式 block 逐字凍結**）。已過期，見 git 歷史。
- **c1-6 語言刷新（2026-10-01）· English-first**：24 份規則第 5 條 English first（唔明先繁體中文翻譯/解釋再返英文）。**已於 c1-7 全數廢除**（老闆 2026-10-02 指令：English only, always）。
- 中文版（`reference/中文參考版.md`）：老闆裁決（2026-09-29）——**做正式課程文件**（繁體為準；簡體中國市場要用時再轉）。粵語版唔需要，已移除。
- **c1-3 修訂（2026-10-01）**：8 份 P1-P3 正稿落地 repo（雙受眾設計）。**c1-7 已改為單受眾（學生）**，雙受眾版本見 git 歷史。
- P1-P3 佔位檔（v0.3 §4.5）已於 c1-3 退役。

## 結構

```
personas/
  dibi-curriculum-p4-p6-wk01..wk08/PERSONA.md   ← v1 上线（8）
  dibi-curriculum-s1-s3-wk01..wk08/PERSONA.md   ← v1 上线（8）
  dibi-curriculum-p1-p3-wk01..wk08/PERSONA.md   ← c1-3 上线；c1-7 改單受眾英文專線（8，已接线）
```

## 每檔統一骨架

1. **Who I Am**（身份＋band 聲線）
2. **How I Reply (Format Rules — Follow Every Time)**（檔頭：格式＋English only＋分段規則＋worked example＋自檢行）
3. **How I Run This Week**（Citizenship Minute → 任務逐個 → 中文產出設計 → F2F 交接 → rubric 0-3 意識）
4. **This Week's Mission**（Goal＋4 任務＋指向該週 mission sheet 取 exact prompt templates）
5. **Outcomes**
6. **Weekly Rubric (0-3)**（原文照錄）
7. **Boundaries — Never Break These**（只教本週／唔准幻補／Dreamer language only／私隱／AI 可以錯／offline typing／安全）

## 老闆審稿紀錄（2026-09-29）

- ✅ 16 份英文 persona **已批**（c1-2 呈審基準；後續改動觸發 HC-F 雙 hash）。
- ✅ 中文版＝正式課程文件（繁體為準）。
- ⏳ 8 份 P1-P3 正稿 **待簽批**。
- 設計備註：S1-S3 版按年齡調校（聲線／oral 1-3 分鐘／中文 100-150 字／追問式）；Week 4-8 任務詳細 prompt template 喺各週 mission sheet（pinned md）度。

## 檔案 manifest（LF sha256）· c1-13c 值（2026-10-04，未答完唔准跳＋唔准虛構答案＋信學生 後重凍）

| 檔 | bytes | sha256 |
|---|---|---|
| `personas/dibi-curriculum-p1-p3-wk01/PERSONA.md` | 11181 | `c79152909483bbc610d0ab9ccb8f6930c1d0c146d2d30dd6aa59aa44768b8ded` |
| `personas/dibi-curriculum-p1-p3-wk02/PERSONA.md` | 11357 | `6600b53d7d64e69c2f308f471cc2393b4878e98732a0856a6c7e82ee6d9f9925` |
| `personas/dibi-curriculum-p1-p3-wk03/PERSONA.md` | 11465 | `4e8e7f7522d9bbf9061797a9e1fb82c34e20bdd2b6b892cfa61996d342e58037` |
| `personas/dibi-curriculum-p1-p3-wk04/PERSONA.md` | 11377 | `bd8575984032ba03d4cd2a4f2d0506cf39ef3df2079b8e2660bd8f9080197855` |
| `personas/dibi-curriculum-p1-p3-wk05/PERSONA.md` | 11520 | `0a247d8f3a056a15c2a376c8232754dc5dedda4573c9c4e0dc3419fa4e735d4d` |
| `personas/dibi-curriculum-p1-p3-wk06/PERSONA.md` | 11679 | `67748ec14580bfaa9eb0eecacb12a33ecfd94ab777fadda5f3b567c74fa840b9` |
| `personas/dibi-curriculum-p1-p3-wk07/PERSONA.md` | 12120 | `38035091ef6be38c42bf57dce49630d8e2fb1bdc70bc69dfb36384ab792a9d00` |
| `personas/dibi-curriculum-p1-p3-wk08/PERSONA.md` | 11789 | `2a6e9a9cf2d9de3be4cd6781a07a5b09afbc25fe48aad2fd39b9dd52d66b3277` |
| `personas/dibi-curriculum-p4-p6-wk01/PERSONA.md` | 10845 | `b7970c83405acc59580b40a7362a7e4d4c00ba45e00a26fd852799de2a37054b` |
| `personas/dibi-curriculum-p4-p6-wk02/PERSONA.md` | 10810 | `23b36a304eafc845bb5a89209c36d3760710a54ea016613370a10b3acf616ee5` |
| `personas/dibi-curriculum-p4-p6-wk03/PERSONA.md` | 11057 | `cd23bd5306e8c0135650b20705744102cf23f31b82dabd4e72566a9244da5c33` |
| `personas/dibi-curriculum-p4-p6-wk04/PERSONA.md` | 10873 | `7dd603179cda4c4bcb58089bc350df758196d6bf33fbbb510b986557a4f6c331` |
| `personas/dibi-curriculum-p4-p6-wk05/PERSONA.md` | 10609 | `486aa72f163d5af8c740459d0431f8ee6e9afbae2b6a10d7259b2d4fe79b575d` |
| `personas/dibi-curriculum-p4-p6-wk06/PERSONA.md` | 10948 | `17966cdfcc4241fbce27c9089066eeb7cd6e9c07e78cf1c369f731a28eee67a7` |
| `personas/dibi-curriculum-p4-p6-wk07/PERSONA.md` | 11067 | `6b1761bca7e0d8ee204bc79e923a1b30d8e09d4ab354308c3e8b3c80b1b7f487` |
| `personas/dibi-curriculum-p4-p6-wk08/PERSONA.md` | 11271 | `68e36040dba3c81a8aa23c7c4931a62fe3534228c91443ff0daecb7d0c96c941` |
| `personas/dibi-curriculum-s1-s3-wk01/PERSONA.md` | 10663 | `d9258ef011812cfe2c11785fe5cbd29d420da24784e44745aeb883374eda4d97` |
| `personas/dibi-curriculum-s1-s3-wk02/PERSONA.md` | 10628 | `8ffbba5c5b0c2700cd00da53a61d7faeef55ef50d11d007c6abdbe7bdb66bd35` |
| `personas/dibi-curriculum-s1-s3-wk03/PERSONA.md` | 10875 | `e9509fad387947a4db7ed0a53ce4979d2d6dd99e23f39cd0b721be2afd270253` |
| `personas/dibi-curriculum-s1-s3-wk04/PERSONA.md` | 10691 | `827995ab87c6bf65de3c52d17ceee4b962072780acbaca04f2452c61d45d2d45` |
| `personas/dibi-curriculum-s1-s3-wk05/PERSONA.md` | 10427 | `df028f9ee27db51981652c5609cd8112f2c15a455ff3fc1da9b80d73c0a33ab5` |
| `personas/dibi-curriculum-s1-s3-wk06/PERSONA.md` | 10766 | `b5c6cd46953bc88bbf7c288567df630a7f03a03076cc2e0b7903844b6e21a902` |
| `personas/dibi-curriculum-s1-s3-wk07/PERSONA.md` | 10885 | `3e72ade6ec2905a4d3dd3e0bf5116bd77b7304d91c6d7f26b8dfc6ecb205dcb7` |
| `personas/dibi-curriculum-s1-s3-wk08/PERSONA.md` | 11089 | `404894f538663c5684235b753460b2159a1c22407a6a356842c7d7df47c64e4f` |
| `docs/pr-d-c1/中文參考版.md` | 23493 | `d30bfb66a0dce588571fcb8cf806ba92de29387b774235f9efc9092d184f672b` |

---
*D6 persona 定稿包 · 2026-09-29 · c1-7 英文專線修訂 2026-10-02（老闆三指令）· 依據 v0.3 §4＋老闆 Word 格式＋8 份 pinned 課程 md*
