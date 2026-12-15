# 🎙 Voice PTT

**Push-to-talk automático para jogos no Windows.** O Voice PTT escuta o seu microfone e
segura a tecla de push-to-talk do jogo **enquanto você fala** — igual à ativação por voz do
Discord, mas funcionando em qualquer jogo que só tem push-to-talk.

Também tem um **modo por tecla**: aperte uma vez para abrir o mic (a tecla fica segurada),
aperte de novo para fechar.

<p align="center">
  <img src="docs/principal.png" width="330" alt="Tela principal">
  &nbsp;&nbsp;
  <img src="docs/overlay.png" width="330" alt="Aba Overlay">
</p>

## ⬇️ Download

Baixe o **`VoicePTT.exe`** na página de [**Releases**](../../releases/latest) e abra. Não precisa
instalar nada.

> Windows 10/11 (64 bits). Como o .exe não é assinado digitalmente, o Windows SmartScreen pode
> avisar na primeira vez: clique em **Mais informações → Executar assim mesmo**.
> A primeira abertura leva alguns segundos (o programa se descompacta).

## ✨ Recursos

- **🤖 Detecção de fala por IA** — reconhece voz humana (rede neural Silero VAD, roda 100% no seu
  PC, sem internet) e ignora teclado, mouse, ventilador e música. Não precisa ajustar nada.
- **📊 Detecção por volume** — alternativa clássica com linha de sensibilidade, calibração
  automática e filtro de ruído (Leve / Média / Forte).
- **⌨ Modo por tecla (toggle)** — a mesma tecla do jogo liga e desliga o mic; enquanto aberto, a
  tecla fica pressionada de verdade.
- **Qualquer tecla ou botão do mouse** — teclado, botão do meio, Mouse 4 e Mouse 5.
- **Atalho global** para ligar/desligar o programa (tecla ou combinação, ex.: `Ctrl + Shift + F9`),
  funciona com o jogo em foco.
- **Overlay na tela** — etiqueta discreta num dos 4 cantos do monitor escolhido mostrando o
  estado do mic. O clique passa através dela e ela não rouba o foco do jogo.
- **Bip de aviso** ao abrir/fechar o mic, com volume e saída de áudio configuráveis.
- **Fica na bandeja** — fechar no X mantém o programa rodando; o ícone muda de cor
  (cinza = desligado, azul = ouvindo, verde = mic aberto).

## 🚀 Como usar

### 1. Configure o jogo
No jogo, coloque o chat de voz em **push-to-talk** e escolha uma tecla (ex.: `V` ou `Mouse 4`).

### 2. Escolha a mesma tecla no Voice PTT
Em **Tecla do push-to-talk**, clique no botão e aperte a mesma tecla ou botão do mouse.

### 3. Escolha o modo

| Modo | Como funciona |
|---|---|
| **🎙 Por voz** | Fale e a tecla é segurada automaticamente; ela é solta ~0,5 s depois que você para. |
| **⌨ Por tecla** | Aperte a tecla uma vez → mic aberto (tecla segurada). Aperte de novo → mic fechado. |

No modo **por voz**, escolha o microfone e o jeito de detectar:
- **🤖 Fala (IA)** *(recomendado)* — não precisa configurar.
- **📊 Volume** — clique em **✨ Ajustar automaticamente** ficando em silêncio por 2 segundos,
  ou arraste a linha amarela: a barra deve passar dela só quando você fala.

### 4. Ligue
Clique no botão redondo (ou use o atalho). No modo por tecla, apertar a tecla do jogo também
já liga o programa.

### 5. Feche no X
O programa continua na bandeja (perto do relógio). Clique com o botão direito no ícone para
**Abrir**, **Ligar/Desligar** ou **Sair**.

## 🖥 Overlay

Na aba **Overlay**, ligue *"Mostrar quando o programa estiver na bandeja"* e clique no canto do
monitor desenhado onde quer a etiqueta. Dá para escolher o monitor e testar com
**👁 Ver na tela por 3 segundos**.

> O overlay aparece em jogos em **janela** ou **tela cheia sem borda** (borderless). Em tela
> cheia exclusiva o jogo cobre tudo — o mesmo acontece com o overlay do Discord.

## ⚙️ Dicas e ajustes

- **Ajustes avançados** (modo por voz): *Tempo para ativar* (evita disparar com estalos) e
  *Tempo para soltar* (quanto tempo de silêncio até soltar a tecla).
- **Atalho global**: escolha algo que o jogo não usa — enquanto o Voice PTT estiver aberto, esse
  atalho não chega nos outros programas.
- No **modo por tecla**, a tecla configurada fica reservada para o Voice PTT enquanto ele estiver
  aberto (ex.: o Mouse 4 deixa de fazer "voltar" no navegador).
- Com **alto-falantes**, vozes do jogo ou música com canto podem ser detectadas como fala.
  Com fone de ouvido isso não acontece.
- As configurações ficam em `%APPDATA%\VoicePTT\config.json`.

## ❓ Problemas comuns

**O jogo não abre o mic** — confira se a tecla do Voice PTT é a mesma do push-to-talk do jogo.
Alguns jogos rodando como administrador só recebem teclas de programas também abertos como
administrador: clique com o botão direito no `VoicePTT.exe` → *Executar como administrador*.

**A barra de nível não se mexe** — confira o microfone escolhido e a permissão em
*Configurações do Windows → Privacidade e segurança → Microfone*.

**Anti-cheat** — o Voice PTT simula teclas pelo Windows (`SendInput`), como programas de macro.
A maioria dos jogos aceita, mas use por sua conta e risco em jogos com anti-cheat rígido.

## 🛠 Rodar e compilar a partir do código

Requer **Python 3.10+** no Windows.

```powershell
pip install -r requirements.txt
python voice_ptt.py
```

Gerar o `.exe` (sai em `dist\VoicePTT.exe`):

```powershell
pip install pyinstaller
.\build.ps1
```

## 📄 Licença e créditos

Código sob a [licença MIT](LICENSE).

- Detecção de fala: [Silero VAD](https://github.com/snakers4/silero-vad) (MIT) —
  o modelo `silero_vad.onnx` é distribuído junto com o programa.
- Interface: [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) ·
  Áudio: [python-sounddevice](https://github.com/spatialaudio/python-sounddevice) ·
  IA: [ONNX Runtime](https://onnxruntime.ai) · Bandeja: [pystray](https://github.com/moses-palmer/pystray)
