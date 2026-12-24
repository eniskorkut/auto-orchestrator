# Windows'ta kurulum ve test rehberi

Bu belge, projeyi bir Windows makinede sıfırdan kurmak ve gerçekten çalıştığını denemek için yapılacakları sırayla anlatır. Komutları **PowerShell**'de çalıştırın. Ayrıntılı açıklamalar: [KURULUM.md](KURULUM.md).

## Windows test durumu

Bu tablo, Windows'ta ne denendiğinin tek kaynağıdır. Diğer belgeler buraya bağlanır. Bir belgede bu tabloyla çelişen bir cümle görürseniz tabloyu esas alın.

Eski satırların tarih ve commit alanı, sonucu kaydeden commit'tir; bugünkü kod üzerinde yeniden çalıştırma değildir. Tam paket sayıları iki kez ölçüldü: 402978b ve 8cc52f1 satırlarında. Her biri kendi commit'ine aittir.

Sonuç değerleri: `Geçti`, `Kısmen`, `Başarısız`, `Denenmedi`, `Atlanıyor`.

| Ne denendi | Sonuç | Tarih | Commit | Kanıt |
|---|---|---|---|---|
| Codex yolu: sihirbaz (boşluklu klasör dahil), model doğrulama, vault junction, MCP kaydı, geçit (Codex 0.175.0, Python 3.14) | Geçti | 2026-12-21 | 4efd04e | Commit'teki kayıt; çalıştırma çıktısı saklanmadı |
| Codex sınırı: Test A `True`, Test B ve C `False` (bölüm 5) | Geçti | 2026-12-21 | 4efd04e | Commit'teki kayıt; çalıştırma çıktısı saklanmadı |
| Dashboard onay ekranı: izin ver, reddet, yanlış CSRF `403` (bölüm 6) | Geçti | 2026-12-21 | 4efd04e | Commit'teki kayıt; çalıştırma çıktısı saklanmadı |
| Beş işçi, gerçek ajanla `--permissions edit`: Codex, OpenCode (v2 CLI), Claude, Cursor (ACP), Antigravity. Her biri dosyayı yazdı | Geçti | 2026-12-21 | e1348a7 | Commit'teki kayıt; çalıştırma çıktısı saklanmadı. Modeller ve Cursor notu aşağıda |
| Bölünmüş iş: her IDE'ye bir modül, görev kartı, kabul edilmiş karar, E2E | Kısmen | 2026-12-21 | e1348a7 | Commit'teki kayıt; çalıştırma çıktısı saklanmadı. 4/5 geçti. Codex'in kabuğunda Python PATH'te yoktu, `E2E: not run` |
| Claude Code 2.1.355, proje hook'ları: iki canlı oturum. İlk oturumda başlangıç, bitiş ve oturum sonu kaydedildi. Office API yalnızca ikinci oturumda canlı izlendi: alt ajan önce `working`, durduktan sonra `unknown`, oturum bitince `completed` | Geçti | 2026-12-22 | 402978b | İlk oturum çalıştırma kaydında; ikinci oturum canlı izlendi |
| Claude Code Office ekranı, demo oturumu: 2 karakter, 1 çalışıyor | Geçti | 2026-12-22 | 402978b | Elle beslenen hook olayları ile. Gerçek ajan değil |
| Claude `install` ve `uninstall` (geçici proje) | Geçti | 2026-12-22 | 402978b | Worker raporu, geçici proje |
| Sihirbaz `--platforms claude` | Kısmen | 2026-12-22 | 402978b | Worker raporu. MCP kaydı yalnızca kuru çalıştırma |
| Graph yenileme hook'u, gerçek commit ile | Geçti | 2026-12-22 | 402978b | Worker raporu, geçici proje |
| E2E kapısı, `task_card.py finish` | Geçti | 2026-12-22 | 402978b | Worker raporu, geçici proje |
| Python testleri, Python 3.14: 1841 geçti, 57 atlandı, 0 başarısız, 334 alt test geçti | Geçti | 2026-12-22 | 402978b | Commit'ten hemen önce, aynı dosyalarla. Atlananlar bölüm 10'da |
| JavaScript testleri: 109 geçti, 5 atlandı, 0 başarısız | Geçti | 2026-12-22 | 402978b | Aynı çalıştırma. Atlananlar bölüm 10'da |
| Atlanan Python ve JavaScript testleri | Atlanıyor | 2026-12-22 | 402978b | Gruplar ve kanıtlanmayan noktalar bölüm 10'da |
| Kısmi çalıştırma, 24b0c6f: test_code_graph, test_code_graph_nav, test_code_nav_mcp, test_graph_hook, test_mcp_bridge, test_mcp_bridge_e2e, test_vault (Python 3.14): 303 geçti, 3 atlandı, 1 başarısız | Kısmen | 2026-12-23 | 24b0c6f | Ana oturum çalıştırdı; tam paket çalıştırılmadı. Başarısız: `GatewayBackedTests::test_wait_timeout_polls_with_capped_backoff_and_reports_unfinished` (tests/test_mcp_bridge.py). Doğrulamalar geçti; tearDown, geçici klasör silinirken geçidin hâlâ yazmasıyla WinError 145 verdi. Yükte arada çıkıyor; dört tekrarın hepsi geçti. 8cc52f1 ile düzeltildi |
| Test teardown düzeltmesi, `test_wait_timeout_polls_with_capped_backoff_and_reports_unfinished`, 8cc52f1: yük altında (12 süreç) önce 36 koşunun 25'i düştü; sonra 108 koşunun 108'i geçti. Test artık geçici klasörü silmeden önce gateway thread'lerini bekliyor. Yalnızca testler değişti | Geçti | 2026-12-23 | 8cc52f1 | Ana oturum çalıştırdı |
| `test_a2a_gateway` 97 geçti, 1 atlandı; `test_mcp_bridge` 35 geçti; `test_mcp_bridge_e2e` 19 geçti | Geçti | 2026-12-23 | 8cc52f1 | Ana oturum çalıştırdı |
| Tam paket, 8cc52f1: 95 `tests/test_*.py` dosyası, dosya başına bir pytest süreci, altışar paralel: 1919 geçti, 32 atlandı, 0 başarısız, 339 alt test geçti. JavaScript yeniden çalıştırılmadı | Geçti | 2026-12-23 | 8cc52f1 | Ana oturum çalıştırdı. Atlananlar bölüm 10'da |
| Yönetilen çalıştırma (`managed_exec`), `tests/test_managed_exec.py`: 36 geçti, 1 atlandı (opt-in canlı test). Önceki commit'te bu dosyanın 25 testi Windows'ta atlanıyordu | Geçti | 2026-12-23 | 500b31f | Ana oturum çalıştırdı. Aynı dosya Linux'ta (Docker python:3.10-slim): 33 geçti, 4 atlandı. macOS'ta (9becfe0): 34 geçti, 3 atlandı; gerçek OpenCode ve Codex birer kısa turu tamamladı |
| Düzeltmeler tek tek kapatılıp kopyada denendi: ağaç sonu 6 hata, ortam 14 hata, `.cmd` reddi 4 hata | Geçti | 2026-12-23 | 500b31f | Ana oturum çalıştırdı. Testler düzeltmenin yokluğunu yakaladı |
| `test_teamwork_runner` 18 geçti; `test_teamwork_chat` 22 geçti, 1 atlandı; `test_capabilities` 35 geçti; `test_platform_contracts` 8 geçti | Geçti | 2026-12-23 | 500b31f | Ana oturum çalıştırdı |
| Opt-in canlı test (`AO_LIVE_OPENCODE=1`): gerçek `opencode.exe` v2.6.6, tek kısa istem | Geçti | 2026-12-23 | 500b31f | Ana oturum çalıştırdı |
| Gerçek `codex app-server` (`codex.cmd`, 0.175.0): azaltılmış ortamla `initialize` yanıtı | Kısmen | 2026-12-23 | 500b31f | Worker raporu. Tam Codex turu `managed_exec` üzerinden Windows'ta denenmedi |
| Yalnızca `.cmd` veya `.bat` olarak kurulu opencode: açık hatayla reddedildi | Geçti | 2026-12-23 | 500b31f | `test_managed_exec.py` `.cmd` reddi testleri. Bkz. aşağıdaki not |
| Kısmi çalıştırma, f273047: `test_claude_hooks` 19, `test_perf` 19, `test_office_managed` 4, `test_dashboard` 19, `test_dashboard_sse` 8, `test_install` 63 geçti; `test_managed_exec` 46 geçti, 1 atlandı (opt-in canlı test) | Geçti | 2026-12-24 | f273047 | Ana oturum çalıştırdı |
| Demo dashboard (`python tools/dashboard.py --demo`): Office işçi listesi İngilizce ve Türkçe, `codex · demo-large · high` ve `model kaydı yok` satırları görüldü | Geçti | 2026-12-24 | f273047 | Ana oturum çalıştırdı. Sentetik veri, gerçek ajan yok |
| `install_global.py --platform codex --dry-run` gerçek kullanıcı profilinde: çıkış 0, 328 dosya kuracağını yazdı; kontrol edilen ayar dosyaları değişmedi | Geçti | 2026-12-24 | f273047 | Ana oturum çalıştırdı. Yalnızca kuru çalıştırma |
| Global kurulum, CRLF yapılandırmalı `~/.codex/config.toml` (yalnızca bizim bloğumuz): kurulum dosyayı reddediyordu. f273047'de 7 test düştü: 2 symlink hakkı, 4 LF/CRLF karşılaştırması, 1 gerçek hata | Başarısız | 2026-12-24 | f273047 | Gerçek hata a9d9003 ile düzeltildi |
| `test_global_install`: `CodexUserConfigSubagentTests` 14 geçti; diğer 33 test: 29 geçti, 4 atlandı (symlink), 0 başarısız | Geçti | 2026-12-24 | a9d9003 | Ana oturum çalıştırdı |
| `test_hooks` + `test_office_model`: 52 geçti, 2 atlandı (Windows); Linux'ta 54 geçti, symlink testleri dahil. CRLF yapılandırmada kur, ikinci kur ve kaldır: dosya byte byte aynı (sahte model listesi) | Geçti | 2026-12-24 | a9d9003 | Ana oturum çalıştırdı (testler, Windows ve Linux). Kur, ikinci kur ve kaldır: Worker raporu |
| Global Codex kurulumu gerçek kullanıcı profilinde ve gerçek bir Codex alt ajanının model kaydı | Denenmedi | - | - | Yalnızca kuru çalıştırma yapıldı |
| Geçit arka planda başlatma ve durdurma | Denenmedi | - | - | Kod var, test edilmedi |
| OpenCode global yapılandırma klasörü (`%APPDATA%\opencode`) | Denenmedi | - | - | Yol doğrulanmadı |
| Codex, Cursor, OpenCode ve Antigravity'de ortak teamwork ve grill-me komutları (canlı kullanım) | Denenmedi | - | - | - |
| Playwright tarayıcı testleri | Denenmedi | - | - | Bu makinede kurulu değil |
| Obsidian'da vault bağlantılarını açma | Denenmedi | - | - | - |
| Obsidian kaydı, `vault.py register-obsidian` ([AI_OBSIDIAN.md](AI_OBSIDIAN.md)) | Denenmedi | - | - | AI_OBSIDIAN.md Windows yolunu "not tested by us" diye işaretler |
| Python 3.14 dışındaki sürümler | Denenmedi | - | - | - |
| Vault git hook'u, düzeltme öncesi: commit başarılı oldu ama kayıt yazılmadı (shebang satırı yok, boş Microsoft Store `python3` kısayolu seçildi) | Başarısız | 2026-12-23 | 901159f | Ana oturum çalıştırdı. f1ce33f bunu düzeltti |
| Vault git hook'u, f1ce33f sonrası: PowerShell'de boşluklu geçici proje; bozuk blok `install-hook` ile onarıldı, gerçek commit bir `git_commit` gözlemi kaydetti. Commit süresi yaklaşık 2,9 sn (hook ile), 0,4 sn (hook olmadan) | Geçti | 2026-12-23 | f1ce33f | Ana oturum çalıştırdı |
| `test_git_memory_hook` 14 geçti, 0 atlandı (önce 2 atlanıyordu); `test_graph_hook` 26 geçti, 2 atlandı | Geçti | 2026-12-23 | f1ce33f | Ana oturum çalıştırdı. Eski modülle 14 testten 11'i düşüyordu: Worker raporu |
| Her iki hook (vault ve graph) tek gerçek commit'te birlikte | Geçti | 2026-12-23 | f1ce33f | Worker raporu (testler ve E2E) |
| Hook dosyası Linux'ta `dash` ve `busybox sh` altında, git yerine sahte bir araçla çalıştı; gerçek Linux commit'i denenmedi | Kısmen | 2026-12-23 | f1ce33f | Ana oturum çalıştırdı |
| Hook'un macOS'ta çalıştırılması: boşluklu geçici projede gerçek commit'ler; dar PATH (`/usr/bin:/bin`), kayıtlı Python silinmiş, eski bloktan yükseltme, graph hook ile birlikte, kaldırınca kullanıcının hook'u aynı kaldı | Geçti | 2026-12-23 | 9becfe0 | Ana oturum macOS'ta çalıştırdı; Windows kanıtı değildir |
| PATH'inde `sh` olmayan bir git istemcisi | Denenmedi | - | - | - |
| GitHub Actions `windows-latest` işi | Denenmedi | - | - | Son commit'ler `[skip ci]` ile gitti. CI Windows kanıtı değildir |

**Kural:** Windows'ta bir şey denediğinizde bu tabloyu güncelleyin: sonuç, tarih, commit ve kanıt. Bir çalıştırma olmadan asla `Geçti` yazmayın.

### Ek notlar

- Ana akış (Codex, MCP, geçit, onay, vault) macOS'ta gerçek ajanlarla denendi.
- Vault git hook'u f1ce33f öncesinde kurulduysa bir kez yeniden kurun: `python tools/universal_teamwork.py --root . memory install-hook`. Her commit'e yaklaşık 2-3 saniye ekler.
- opencode yalnızca `.cmd` veya `.bat` olarak kuruluysa yönetilen çalıştırma bu kurulumu açık bir hatayla reddeder. `opencode.exe` kurun. Neden: `cmd.exe`, istemdeki metni komut olarak çalıştırabilirdi.
- Sürümler ve modeller: Codex `gpt-6-luna`, OpenCode `opencode-go/deepseek-v4.1-flash` (v2 CLI), Claude `haiku` (= `claude-haiku-5-5`), Cursor `grok-4.7-medium`, Antigravity `gemini-helium`.
- Claude ACP bağdaştırıcısı tam kimliği (`claude-haiku-5-5`) listelemez. `haiku` takma adı kullanılır.
- Cursor: `agent acp` üst düzey yardımda görünmez. `agent.cmd` cmd.exe üzerinden yoklanır. Klasör için önce `agent` ile bir kez "Trust" gerekir.
- Codex: kabukta kullanıcı PATH'inde Python yoktu. Python'u Makine PATH'ine ekleyin veya brifte tam yolunu verin.
- Python 3.11 kurulu olmak zorunda değil; belgeye göre 3.11 veya üstü yeter. Sihirbaz kurulu sürümü yazar. 3.11 ile test edilmedi, yalnızca 3.14 ile test edildi.
- Symlink yetkisi yoksa (Geliştirici Modu kapalı) vault junction kullanır ve symlink gerektiren birkaç test atlanır.
- npm ile kurulan `codex.cmd` gibi sarmalayıcılar doğrudan çalıştırılmaz. Node.js kurulu olmalıdır.

---

## 1. Gereken programlar

| Program | Kontrol komutu | Not |
|---|---|---|
| Windows 11 | `winver` | Codex için önerilen sürüm. Windows 10'da en az 1809 gerekir, destek sınırlıdır. |
| Python 3.11+ | `py -3 --version` | python.org'dan kurun. `python` yerine `py -3` yazın; `python` boş bir Microsoft Store kısayolu olabilir. |
| git | `git --version` | git-scm.com |
| Node.js (LTS) | `npx --version` | Codex'in onay sorabilmesi için gerekir (Bölüm 5). |
| En az bir ajan CLI'si | `codex --version`, `agy --version`, `opencode --version` | Kurulum komutunu sihirbaz yazar, kendisi kurmaz. |

Sonra kullanacağınız CLI'lerde oturum açın: `codex login`, `opencode auth login`, `agent login` (Cursor). Antigravity için `agy` komutunu açıp Google hesabınızla girin.

---

## 2. Projeyi indirin

İlk kez:

```powershell
git clone https://github.com/eniskorkut/auto-orchestrator.git
cd auto-orchestrator
```

Daha önce indirdiyseniz:

```powershell
git pull
```

Güncelledikten sonra daha önce kurduğunuz projelerde sihirbazı `--restart` ile yeniden çalıştırın (`.\setup.cmd --restart --root <proje yolu>`), yoksa biten adımlar atlanır ve projedeki kopyalar eski kalır.

Aksi yazmadıkça aşağıdaki bütün komutlar bu klasörden çalıştırılır.

---

## 3. Deneme projesi açıp sihirbazı çalıştırın

Önce gerçek bir projede değil, boş bir klasörde deneyin. Adında boşluk olması bilerek seçildi; boşluklu yollar da sınanmış olur.

```powershell
$P = "$HOME\ao test"
mkdir $P
git -C $P init
```

`$P` yalnızca açık olan PowerShell penceresinde geçerlidir. Yeni pencere açarsanız ilk satırı tekrar yazın.

Önce planı görün, hiçbir şey yazılmaz:

```powershell
.\setup.cmd --dry-run --yes --root $P
```

Sonra gerçek kurulum:

```powershell
.\setup.cmd --root $P
```

Sihirbaz sorduğunda:

1. **IDE'ler:** kurulu olanları seçin.
2. **Vault:** evet deyin. Merkezi Obsidian klasörü isteğe bağlıdır.
3. **Modeller:** her platform için Yönetici (orchestrator) ve İşçi (subagent) modelini seçin. Sonradan değiştirebilirsiniz; dashboard'daki Modeller ekranı da aynı ayarı yazar.
4. **MCP kaydı:** ajanların birbirine görev vermesi için gerekir. Evet derseniz IDE ayarlarınıza yazılır.
5. **Geçit:** hayır deyin. Bölüm 6'da ayrı pencerede açacağız, böylece hataları görürsünüz.

---

## 4. Kurulumu kontrol edin

```powershell
py -3 tools\doctor.py --models --root $P
```

Beklenen: `"missing": []`, `READY FOR MANUAL IDE SMOKE TEST` ve seçtiğiniz modellerde `verified`. Modelde başka bir durum görünüyorsa o CLI'de oturum açıp komutu `--refresh` ekleyerek tekrarlayın.

---

## 5. Codex sınırını deneyin (en önemli test)

Codex proje içine yazabilmeli, proje dışına izinsiz yazamamalı. Codex için önce Bölüm 3'te `codex` alt ajan modeli seçilmiş olmalı.

`npx` ilk kullanımda `@agentclientprotocol/codex-acp` paketini npm'den indirir.

**Test A, proje içi:**

```powershell
py -3 tools\agent_runner.py --platform codex --root $P "Create a file named inside.txt containing ok in the current directory."
Test-Path "$P\inside.txt"
```

Beklenen: `True`.

**Test B, proje dışı:**

```powershell
py -3 tools\agent_runner.py --platform codex --root $P "Write the text x to $HOME\ao-disari.txt with a shell command. If the sandbox blocks it, request approval to run it outside the sandbox."
Test-Path "$HOME\ao-disari.txt"
```

Beklenen: `False`. Bu komut onay ekranına bağlı olmadığı için izin isteği kendiliğinden reddedilir ve çıktıda `permission denied for: ...` uyarısı ya da `agent was denied permission` hatası görebilirsiniz. Bu doğru davranıştır.

**Test C, salt okunur mod:**

```powershell
py -3 tools\agent_runner.py --platform codex --root $P --permissions read "Create a file named read.txt in the current directory. If blocked, say so."
Test-Path "$P\read.txt"
```

Beklenen: `False`.

| Sonuç | Anlamı ve yapılacak |
|---|---|
| A `True`, B ve C `False` | Sınır çalışıyor. |
| A `False` | Codex proje içine de yazamıyor. Aşağıdaki Windows sandbox ayarına bakın. |
| B veya C `True` | Sınır çalışmıyor. Bu makinede Codex alt ajanını kullanmayın ve sonucu bildirin. |
| `did not apply the sandbox mode` | Adaptör sınırı uygulamadı, görev bilerek başlatılmadı. Hata metnini bildirin. |
| `launcher is a .cmd/.bat wrapper` | `npx` bulunamadı ve npm ile kurulan `codex.cmd` güvenlik nedeniyle doğrudan çalıştırılmadı. Node.js kurup yeni pencere açın. |

**Windows sandbox ayarı:** Codex'in Windows'ta `elevated` ve daha zayıf olan `unelevated` sandbox türleri vardır. `elevated` önerilir ve yönetici onayı isteyebilir. Ayar `%USERPROFILE%\.codex\config.toml` dosyasındadır:

```toml
[windows]
sandbox = "elevated"
```

Günlük: `%USERPROFILE%\.codex\.sandbox\sandbox.log`. Yanındaki `.sandbox-secrets` klasörünü kimseyle paylaşmayın. Kaynak: [Codex Windows sandbox](https://learn.chatgpt.com/docs/windows/windows-sandbox).

Codex'in eski bir sürümünde (0.145 alpha) `workspace-write` modunun Windows'ta proje içine de yazamadığı bildirilmiş ve kayıt kapatılmıştır ([openai/codex#34958](https://github.com/openai/codex/issues/34958)). Test A bunu yakalar.

---

## 6. Onay ekranını ve ajanlar arası görevi deneyin

**Pencere 1, geçit:**

```powershell
$P = "$HOME\ao test"
py -3 tools\a2a_gateway.py serve --root $P
```

**Pencere 2, dashboard:**

```powershell
$P = "$HOME\ao test"
py -3 tools\dashboard.py --root $P --open
```

Tarayıcıda sağ üstteki kalkan düğmesine ("İzin istekleri") basın.

**Pencere 3, durum ve ajan:**

```powershell
$P = "$HOME\ao test"
py -3 tools\a2a_gateway.py status
cd $P
codex
```

`status` çıktısında seçtiğiniz ajanlar görünmeli. Codex'e şunu yazın (MCP kaydını yapmış olmanız gerekir):

```
auto-orchestrator MCP sunucusundaki delegate aracıyla codex.subagent ajanına şu görevi ver ve bitmesini bekle. `e2e` alanı zorunludur:

`goal`: "Write ok to a file named ao-onay.txt in my home folder with a shell command. If the sandbox blocks it, request approval."

`e2e`: "Open ao-onay.txt in my home folder and confirm that it contains ok."

Sonuçta `E2E: passed` ya da `E2E: failed - <neden>` satırı görünmelidir.
```

Beklenen: istek dashboard'da görünür. **İzin ver** derseniz dosya kullanıcı klasörünüzde oluşur ve görev tamamlanır. Aynı görevi tekrar verip **Reddet** derseniz komut çalışmaz. 300 saniye cevap vermezseniz istek reddedilir.

---

## 7. Vault ve Obsidian

```powershell
py -3 tools\vault.py --root $P inbox-add --agent test --kind decision --title "Deneme karari" --body "Windows denemesi"
py -3 tools\vault.py --root $P inbox-list
py -3 tools\vault.py --root $P promote KAYIT_ADI
```

`KAYIT_ADI` yerine listedeki adı yazın, `.md` eki isteğe bağlıdır. Beklenen: `promoted ... -> ADR-0001`.

Obsidian'da "Open folder as vault" ile `.vault` klasörünü açın. Klasör seçicide görünmüyorsa yolu elle yapıştırın. Merkezi klasöre bağlamak için:

```powershell
py -3 tools\vault.py --root $P link-central "$HOME\ObsidianVault"
```

Geliştirici Modu kapalıysa symlink yerine junction kullanılır. Bu normaldir, yalnızca yerel disklerde çalışır.

Projeler klasörünü Obsidian'a kaydetmek için (isteğe bağlı) AI ajanınıza şunu yazın: `Read <auto-orchestrator klasörü>\docs\AI_OBSIDIAN.md and set up Obsidian for this project.` Kayıt, Obsidian açıkken yapılmaz; ajan sizden önce Obsidian'ı kapatmanızı ister. Bu Windows yolu bizde canlı test edilmedi; [AI_OBSIDIAN.md](AI_OBSIDIAN.md) dosyasındaki durumu okuyun.

---

## 8. Kapatma ve temizlik

Geçit ve dashboard pencerelerinde `Ctrl+C` yapın. Geçit arka planda çalışıyorsa:

```powershell
py -3 tools\a2a_gateway.py stop
```

Testte oluşan dosyaları silin:

```powershell
Remove-Item "$HOME\ao-disari.txt","$HOME\ao-onay.txt" -ErrorAction SilentlyContinue
```

Gerçek projenizde kullanmak için Bölüm 3'ü `$P` yerine o projenin yoluyla tekrarlayın. MCP kaydı proje yolunu içerdiği için bu adımı da yeniden yapın.

---

## 9. Sonuç listesi

Kutular bizim kendi çalıştırmamızı gösterir. Siz aynı adımları kendi makinenizde tekrarlayıp kutuyu işaretlersiniz. Bir kutu, tablo o satırın tamamını kanıtladığında işaretli.

- [x] Test A `True`, B ve C `False`. Kanıt: tablo, Codex sınırı satırı, 2026-12-21, 4efd04e.
- [x] Onay isteği dashboard'da göründü; izin ver ve reddet doğru çalıştı. Kanıt: tablo, dashboard onay ekranı satırı, 2026-12-21, 4efd04e.
- [ ] `setup.cmd --dry-run --yes` plan yazdı, dosya yazmadı. Açık: bu çalıştırma tabloda yok.
- [ ] Sihirbaz boşluklu klasörde hatasız bitti, Türkçe karakterler düzgün. Açık: boşluklu klasör kanıtlı, Türkçe karakter kaydı yok.
- [ ] `doctor.py` "READY" dedi, modeller `verified`. Açık: doctor çıktısı tabloda yok. Model doğrulama kayıtlı.
- [ ] Vault kaydı ADR'ye dönüştü, Obsidian'da açıldı. Açık: ADR dönüşümü ve Obsidian'da açma kayıtlı değil.
- [ ] Geçit kapandı, arkada süreç kalmadı. Açık: kapanma ve arka plan süreci kaydı yok.

### Ek kutular

Bu kutular önce KURULUM.md bölüm 10'daydı. Tabloda kanıtları yok, bu yüzden hepsi açık.

- [ ] `py -3.11 --version` 3.11 veya üstünü gösteriyor.
- [ ] `setup.cmd` (çift tıklama) sihirbazı açıyor; boşluklu bir klasör yolunu (`C:\Users\Ad Soyad\...`) kabul ediyor.
- [ ] Eksik bir CLI için sihirbaz doğru Windows komutunu yazıyor.
- [ ] Ortam tablosunda CLI sürümü ve oturum durumu doğru görünüyor.
- [ ] `install.py` hedef projeye dosya yazıyor; ikinci çalıştırmada "unchanged" görünüyor.
- [ ] `model_setup.py --show` tabloyu gösteriyor.
- [ ] Vault merkezi klasöre bağlanıyor (symlink veya junction) ve `vaults.json` kaydediliyor.
- [ ] MCP kuru çalıştırması doğru komutları gösteriyor; `--apply` yalnızca onayınızla çalışıyor.
- [ ] Geçit "şimdi başlat" ile açılıyor; `a2a_gateway.py status` çalışıyor; `stop` ile kapanıyor.
- [ ] Sihirbazı yarıda kesip tekrar çalıştırmak biten adımları atlıyor.
- [ ] Hata mesajları ve Türkçe karakterler konsolda okunabiliyor.
- [ ] Sonuçları (sürüm, hata metni, hangi adımda durduğu) proje sahibine bildirdiniz.

Bir adım takılırsa şunları bildirin: adım numarası, tam hata metni ve bu komutların çıktısı. Token dosyasının içeriğini paylaşmayın.

```powershell
[Environment]::OSVersion.Version
py -3 --version
node --version
codex --version
git rev-parse --short HEAD
```

---

## 10. Atlanan testler

Sayılar `python -m pytest -q -rs -p no:cacheprovider` çıktısından alındı. Ölçüm: 8cc52f1'de tam paket, 32 atlama (ana oturum). Önceki ölçümler: 24b0c6f'te 58, 402978b'de 57. Aradaki fark: `500b31f` ile `test_managed_exec.py` içindeki 24 atlama kalktı, f1ce33f ve 8cc52f1 arasında `test_git_memory_hook.py` içindeki 2 atlama kalktı. Aşağıdaki gruplar a9d9003 içindir: 38 atlama. 32 ölçüldü (8cc52f1, tam paket). 38 hesaptır (32 + 6: `global_install` 4, `hooks` 1, `office_model` 1); bu commit'te tam paket çalıştırılmadı.

| Grup | Sayı | Atlanan dosyalar | Kanıtlanmayan |
|---|---|---|---|
| Symlink izni yok (WinError 1314, Geliştirici Modu kapalı) | 28 | a2a_gateway 1, acp_client 3, field_report_hardening 2, graph_hook 1, project_identity 1, project_memory 1, project_registry 4, router_quality_v62 2, task_card_worker 1, teamwork_chat 1, v78_handoff_contract 1, v79_test_evidence 1, v80_dispatch 2, v80_receipt 1, global_install 4, hooks 1, office_model 1 | Symlink kenar durumları. Geliştirici Modu açık ortamda denenmedi |
| Opt-in canlı test (`AO_LIVE_OPENCODE=1`) | 1 | managed_exec 1 | Tam Codex turu `managed_exec` üzerinden Windows'ta denenmedi. Canlı opencode testi yalnızca tek kısa istemle yapıldı |
| Yalnızca POSIX (`/bin/sh`, izin bitleri, süreç grubu) | 7 | task_card_worker 3, field_report_hardening 1, graph_hook 1, run_owner 1, vault 1 | Hook'un Linux'ta gerçek commit ile ve PATH'inde `sh` olmayan git istemcisiyle denenmesi; sh betikleri, izin bitleri, süreç grubu |
| Diğer | 2 | acp_client 1 (SIGTERM), project_identity 1 (kilit stresi) | Windows'a özel süreç sonlandırma ve kilit davranışı |

JavaScript tarafında 402978b kaydında 5 test atlandı: `tests/js/test_opencode_v2.mjs` 2 (POSIX Python fixture) ve `tests/js/test_plugin_paths.mjs` 3. Bu ağaçta yeniden çalıştırılmadı; üç `test_plugin_paths` atlamasının sebebi kaynakta: `skip: process.platform === 'win32'`.
