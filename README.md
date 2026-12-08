# Lacev-App-Cap - Plant Electrome Capture

Aplicativo de aquisicao bioeletrica em tempo real desenvolvido no Laboratorio de Cognicao e Eletrofisiologia Vegetal (LACEV / PPGFV / UFPel) para captura serial multicanal (ESP32, Arduino e placas de aquisicao diferenciais/capacitivas) com auditoria automatica de taxa de amostragem e qualidade de sinal.

---

## Instalacao Rapida no Windows (Instalador Unico com Drivers do ESP32)

Nao e necessario instalar Python, Git ou buscar drivers manualmente:

1. Acesse **[Releases](https://github.com/destritux/Lacev-App-Cap/releases/latest)**.
2. Baixe **`LacevAppCap-Setup-x64.exe`**.
3. Execute o instalador (clique em **Mais informacoes** -> **Executar assim mesmo** caso o Windows SmartScreen exiba alerta).
4. Mantenha marcadas as opcoes de instalacao dos drivers USB-Serial do ESP32 (**Silicon Labs CP210x** e **WCH CH340/CH341**) e conclua.
5. Conecte o ESP32 na porta USB e abra o **Lacev-App-Cap** pelo atalho na Area de Trabalho ou Menu Iniciar.

> **Versao portatil (sem instalador):** Tambem e possivel baixar **`LacevAppCap-Windows-x64.zip`**, extrair e usar o botao **`Driver ESP32`** na interface (ou executar `drivers\install_drivers_windows.bat` como Administrador).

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
