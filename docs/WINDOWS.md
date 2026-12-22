# Windows'ta kurulum ve test rehberi

Bu belge, projeyi bir Windows makinede sıfırdan kurmak ve gerçekten çalıştığını denemek için yapılacakları sırayla anlatır. Komutları **PowerShell**'de çalıştırın. Ayrıntılı açıklamalar: [KURULUM.md](KURULUM.md).

**Şu anki durum:** Ana akış (Codex, MCP, geçit, onay, vault) macOS'ta gerçek ajanlarla denendi. Codex yolu Windows 11'de de denendi (Codex 0.175.0, Python 3.14): sihirbaz (boşluklu klasör dahil), model doğrulama, vault junction, MCP kaydı, geçit, Codex sınırı (Test A `True`, B ve C `False`) ve dashboard onay ekranı (izin ver, reddet, yanlış CSRF `403`) çalıştı. Beş işçi de Windows 11'de gerçek ajanla `--permissions edit` ile denendi ve dosyayı yazdı: Codex `gpt-6-luna`, OpenCode `opencode-go/deepseek-v4.1-flash` (v2 CLI), Claude `haiku` (= `claude-haiku-5-5`), Cursor `grok-4.7-medium` (ACP; `agent acp` üst düzey yardımda görünmez, `agent.cmd` cmd.exe üzerinden yoklanır, klasör için önce `agent` ile bir kez "Trust" gerekir), Antigravity `gemini-helium`. Bölünmüş iş (her IDE'ye bir modül, görev kartı + kabul edilmiş karar + E2E) 4/5 geçti; Codex'in kabuğunda kullanıcı PATH'indeki Python yoktu ve işi yapmadan `E2E: not run` dedi: Python'u Makine PATH'ine ekleyin veya brifte tam yolunu verin. Claude ACP bağdaştırıcısı tam kimliği (`claude-haiku-5-5`) listelemez, `haiku` takma adı kullanılır.

Windows'a özel notlar: Python 3.11 kurulu olmak zorunda değil, 3.11 veya üstü yeter (sihirbaz kurulu sürümü yazar). Symlink yetkisi yoksa (Geliştirici Modu kapalı) vault junction kullanır ve symlink gerektiren birkaç test atlanır. npm ile kurulan `codex.cmd` gibi sarmalayıcılar doğrudan çalıştırılmaz; Node.js kurulu olmalıdır.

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

- [ ] `setup.cmd --dry-run --yes` plan yazdı, dosya yazmadı.
- [ ] Sihirbaz boşluklu klasörde hatasız bitti, Türkçe karakterler düzgün.
- [ ] `doctor.py` "READY" dedi, modeller `verified`.
- [ ] Test A `True`, B ve C `False`.
- [ ] Onay isteği dashboard'da göründü; izin ver ve reddet doğru çalıştı.
- [ ] Vault kaydı ADR'ye dönüştü, Obsidian'da açıldı.
- [ ] Geçit kapandı, arkada süreç kalmadı.

Bir adım takılırsa şunları bildirin: adım numarası, tam hata metni ve bu komutların çıktısı. Token dosyasının içeriğini paylaşmayın.

```powershell
[Environment]::OSVersion.Version
py -3 --version
node --version
codex --version
git rev-parse --short HEAD
```
