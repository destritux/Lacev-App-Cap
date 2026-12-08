# Lacev-App-Cap - Plant Electrome Capture

Aplicativo de aquisicao bioeletrica em tempo real desenvolvido no Laboratorio de Cognicao e Eletrofisiologia Vegetal (LACEV / PPGFV / UFPel) para captura serial multicanal (ESP32, Arduino e placas de aquisicao diferenciais/capacitivas) com auditoria automatica de taxa de amostragem e qualidade de sinal.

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

## Principais Recursos

* **Deteccao Automatica de Taxa de Amostragem (`Hz`)**: mede continuamente a frequencia real de chegada dos pacotes do sensor usando relogio monotonico, calcula jitter temporal (`ms`) e ajusta dinamicamente os buffers de visualizacao e gravacao em disco.
* **Auditoria de Aliasing de Rede (50/60 Hz) - Protocolo LACEV v1.0**: calcula em tempo real a frequencia de rebatimento (`f_alias`) da rede eletrica para o `fs` detectado e alerta caso o aliasing invada a faixa biologica vegetal **P1-P5 (<= 3,5 Hz)** ou caso `fs < 10 Hz`.
* **Monitoramento de Qualidade por Canal**: identifica automaticamente eletrodo aberto/plano (`FLATLINE`), excesso de picos espurios (`SPIKES`), pacotes invalidos/NaN e exibe desvio-padrao ao vivo por canal.
* **Visualizacao Dual em Tempo Real**:
  * **Waveform**: series temporais em segundos relativos com ativacao/ocultacao individual de canais e marcadores verticais de eventos.
  * **Live PSD (P2-P5)**: espectro de potencia ao vivo com sobreposicao das bandas canonicas **P2** (`0.008-0.040 Hz`), **P3** (`0.040-0.150 Hz`), **P4** (`0.150-0.800 Hz`) e **P5** (`0.800-3.500 Hz`).
* **Marcador de Eventos Experimentais**: registra estimulos (`Baseline_Start`, `Stimulus_On`, `Watering`, `Light_Off`, ou rotulos customizados) com timestamp Unix epoch e ISO UTC em `<run>_events.csv`.
* **Metadados Automaticos da Sessao**: gera `<run>_metadata.json` contendo `detected_fs_hz`, `jitter_ms`, `computed_mains_alias_hz`, contagem de pacotes, erros e configuracao de canais.
* **Integracao Direta com o LacevApp v4**: permite gravar no formato padrao por canal (`<nome>_r<N>/<canal>/`) ou diretamente no formato `raw/<Analysis Name>/` pronto para analise no [LacevApp](https://github.com/destritux/LacevApp) (salvando metadados e eventos separadamente em `metadata/`).
* **Gravacao Segura em Chunks**: flush periodico em CSV (`timestamp,value`) com `fsync` e reconexao serial automatica.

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
