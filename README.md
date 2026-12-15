# Lacev-App-Cap - Plant Electrome Capture (v2.2)

Aplicativo de aquisicao bioeletrica em tempo real desenvolvido no Laboratorio de Cognicao e Eletrofisiologia Vegetal (LACEV / PPGFV / UFPel) para captura serial multicanal (ESP32, Arduino e placas de aquisicao diferenciais/capacitivas) com auditoria automatica de taxa de amostragem e qualidade de sinal.

---

## Manual do Usuario / User Manual (PDF)

Guias ilustrados passo a passo para usuarios sem experiencia previa em programacao (incluindo instalacao com drivers ESP32, Pre-Flight Check, modos USB Serial e Wi-Fi UDP, monitoramento ao vivo de Waveform, PSD P2-P5 e Sincronia C1-Ck, marcacao de eventos e integracao direta com o LacevApp v4):

* **Portugues (PDF):** [docs/LacevAppCap_Manual_PT.pdf](docs/LacevAppCap_Manual_PT.pdf)
* **English (PDF):** [docs/LacevAppCap_Manual_EN.pdf](docs/LacevAppCap_Manual_EN.pdf)

Os arquivos-fonte LaTeX e as capturas de tela encontram-se em `docs/src/` e `docs/screenshots/`.

---

## Como Instalar no Windows (Passo a Passo - Sem Precisar de Python)

Este guia foi feito para qualquer usuario instalar o programa e os drivers do ESP32 no Windows 10 ou Windows 11 em poucos minutos, sem usar terminal nem instalar Python:

### Passo 1: Baixar o instalador
1. Acesse a pagina da versao mais recente: **[Releases do Lacev-App-Cap](https://github.com/destritux/Lacev-App-Cap/releases/latest)**.
2. Na secao **Assets** (no final da pagina), clique em **`LacevAppCap-Setup-x64.exe`** para baixar o instalador unico.

### Passo 2: Executar o instalador
1. Abra a pasta **Downloads** e de duplo clique em **`LacevAppCap-Setup-x64.exe`**.
2. Se aparecer a tela azul do **Windows SmartScreen** (*"O Windows protegeu o computador"* — comportamento normal em softwares academicos sem certificado comercial):
   - Clique em **Mais informacoes**.
   - Clique em **Executar assim mesmo**.
3. Quando o Windows pedir permissao de Administrador (**Controle de Conta de Usuario / UAC**), clique em **Sim** (necessario para instalar os drivers USB do ESP32).

### Passo 3: Instalar o programa e os drivers do ESP32
1. Selecione o idioma **Portugues (Brasil)** e clique em **Avancar**.
2. Na tela de tarefas adicionais, **mantenha marcadas** as duas opcoes de driver USB-Serial do ESP32:
   - `[x] Instalar driver USB ESP32 - Silicon Labs CP210x (CP2102 / CP2104)`
   - `[x] Instalar driver USB ESP32 - WCH CH340 / CH341`
3. Clique em **Instalar** e aguarde a instalacao automatica do programa e dos drivers.
4. Ao final, clique em **Concluir**. O atalho **Lacev-App-Cap** estara disponivel na **Area de Trabalho** e no **Menu Iniciar**.

### Passo 4: Conectar o ESP32 e iniciar a captura
1. Conecte o cabo USB do ESP32 ao computador (use um cabo USB de dados, nao apenas de carregamento).
2. Abra o **Lacev-App-Cap** e clique em **Refresh** ao lado de **Port**.
3. Selecione a porta **`COMx`** detectada (ex.: `COM3`, `COM4`), escolha a pasta em **Save to...** e clique em **Start Capture**.
4. A taxa de amostragem (`Sensor Hz`) sera detectada automaticamente assim que os dados chegarem.

### Solucao de problemas no Windows
* **A porta `COM` nao apareceu:** desconecte e reconecte o cabo USB apos a instalacao, ou clique no botao **`Driver ESP32`** dentro do aplicativo (ou em **Menu Iniciar -> Lacev-App-Cap - Reinstalar Drivers ESP32**).
* **Testar sem o ESP32 conectado:** selecione a porta **`SIMULATE`** para testar toda a interface e gravacao de arquivos CSV.
* **Versao portatil (sem instalador):** caso prefira nao instalar no sistema, baixe **`LacevAppCap-Windows-x64.zip`** em Releases, clique com o botao direito -> **Extrair Tudo...**, execute **`drivers\install_drivers_windows.bat`** como Administrador e abra **`LacevAppCap.exe`**.

---

## Instalacao no Linux

1. Baixe **`LacevAppCap-Linux-x64.tar.gz`** em **[Releases](https://github.com/destritux/Lacev-App-Cap/releases/latest)**.
2. Os drivers `cp210x` e `ch341` ja vem integrados ao kernel Linux. Para liberar permissao de leitura na porta USB serial (uma unica vez), execute:
   ```bash
   sudo usermod -aG dialout $USER
   ```
   *(faca logout e login apos o comando)*.
3. Extraia e execute:
   ```bash
   tar -xzf LacevAppCap-Linux-x64.tar.gz
   ./LacevAppCap/LacevAppCap
   ```

---

## Principais Recursos (v2.2)

* **Pre-Flight Check (Diagnostico Pre-Captura de 5 s)**: testa contato de eletrodos antes de gravar, detectando canal plano/desconectado (`FLATLINE`), excesso de picos espurios (`SPIKES`), dominancia de ruido de rede 50/60 Hz (%) e risco de aliasing.
* **Deteccao Automatica de Taxa de Amostragem (`Hz`) e Numero de Canais (`Auto` / 1-8)**: mede continuamente a frequencia real e o jitter temporal (`ms`) do sensor, detecta automaticamente o numero de canais enviados pelo firmware e ajusta os buffers dinamicamente.
* **Entrada Serial USB e Telemetria Wi-Fi UDP (ESP32 sem fio)**: captura via porta serial (`pyserial`) ou via socket UDP (aceitando pacotes CSV ou JSON de placas ESP32 sem fio).
* **Auditoria de Aliasing de Rede (50/60 Hz) - Protocolo LACEV v1.0**: calcula `f_alias` em tempo real e alerta caso o aliasing invada a faixa biologica vegetal **P1-P5 (<= 3,5 Hz)** ou caso `fs < 10 Hz`.
* **Visualizacao Tripla em Tempo Real**:
  * **Waveform**: series temporais em segundos relativos com toggle individual de canais e marcadores de eventos.
  * **Live PSD (P2-P5)**: espectro de potencia ao vivo com sobreposicao das bandas **P2** (`0.008-0.040 Hz`), **P3** (`0.040-0.150 Hz`), **P4** (`0.150-0.800 Hz`) e **P5** (`0.800-3.500 Hz`).
  * **Live Synchrony (C1 vs Ch)**: correlacao de Pearson movel e coerencia espectral na faixa biologica (`0.008-3.5 Hz`) entre o canal de referencia (`C1`, ex.: caule) e os demais canais (`C2..Cn`, ex.: folhas).
* **Resiliencia Multi-Dia (Rotacao de Blocos + Gap Log)**: rotacao automatica de CSVs a cada `60`, `360` ou `1440` min e registro de lacunas/reconexoes em `<run>_gaps.csv`.
* **Telemetria Ambiental, Fotoperiodo e Marcadores de Eventos**: extrai campos ambientais (`T`, `RH`, `Light`, `PAR`) para `<run>_env.csv`, oferece botao rapido `Light: ON/OFF` e marcacao de eventos (`<run>_events.csv`).
* **Perfis Salvos (Presets JSON)**: presets prontos por especie/protocolo (`Soja Faraday`, `Campo ESP32 UDP`, `OpenBCI`, `Cana/Arroz`) com suporte a salvar/excluir perfis personalizados.
* **Metadados e Integracao Direta com o LacevApp v4**: gera `<run>_metadata.json` completo e suporta gravacao direta em `raw/<Analysis Name>/` (mantendo metadados, eventos, gaps e ambiente em `metadata/`).

---

## Execucao a Partir do Codigo-Fonte

```bash
git clone https://github.com/destritux/Lacev-App-Cap.git
cd Lacev-App-Cap
python3 -m venv .venv
source .venv/bin/activate  # No Windows: .venv\Scripts\activate
pip install -r requirements.txt
python3 LACEV-App.py
```

Para testar sem hardware conectado, selecione a porta **`SIMULATE`** na interface.

---

## Licenca
MIT License - Laboratorio de Cognicao e Eletrofisiologia Vegetal (LACEV / UFPel).
