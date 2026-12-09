"""SageMaker Pipeline for fine-tuning Llama 3.2 3B (Lab 4C), on SageMaker Python SDK v3.

Steps: PreprocessDollyDataset (processing) -> FineTuneLlama (JumpStart training) -> RegisterLlamaModel
(model registry, PendingManualApproval). Step names, config keys and the registered model package contract
(inference image + model.tar.gz, instance lists) are unchanged from the SDK v2 version, so run_pipeline.py and
the model-deploy repo need no change.

Why SDK v3: SDK v2's JumpStartEstimator refuses to train this model (VulnerableJumpStartModelError), because
its JumpStart training script pins packages with known vulnerabilities (black, brotli, transformers). SDK v3's
ModelTrainer.from_jumpstart_config, which Lab 3B uses, doesn't run that check. NOTE: this only removes the
SDK's check. The training job still runs the same JumpStart training script and packages; that risk was
reviewed and accepted for the workshop. Revisit when JumpStart publishes a patched training image.
"""
import mlflow
from sagemaker.core.image_uris import retrieve as retrieve_image_uri
from sagemaker.core.jumpstart.configs import JumpStartConfig
from sagemaker.core.processing import ProcessingOutput, ScriptProcessor
from sagemaker.core.shapes.shapes import ProcessingS3Output
from sagemaker.core.training.configs import Compute, InputData, OutputDataConfig
from sagemaker.core.workflow.pipeline_context import PipelineSession
from sagemaker.mlops.workflow.model_step import ModelStep
from sagemaker.mlops.workflow.pipeline import Pipeline
from sagemaker.mlops.workflow.steps import CacheConfig, ProcessingStep, TrainingStep
from sagemaker.serve.model_builder import ModelBuilder
from sagemaker.train.model_trainer import ModelTrainer

from .config import Config

# Every type in model-deploy-repo/deploy-config.json must be listed here.
INFERENCE_INSTANCES = ["ml.g6.xlarge", "ml.g6.2xlarge", "ml.g6.4xlarge", "ml.g5.xlarge", "ml.g5.2xlarge",
                       "ml.g5.4xlarge", "ml.g5.12xlarge", "ml.p3.2xlarge", "ml.p3.8xlarge"]
TRANSFORM_INSTANCES = ["ml.g5.xlarge", "ml.g5.2xlarge", "ml.g5.4xlarge", "ml.g5.12xlarge"]


def get_pipeline(
    region=None,
    role=None,
    default_bucket=None,
    pipeline_name=None,
    model_package_group_name=None,
    base_job_prefix=None,
    sagemaker_project_name=None,
    training_instance_type=None,
):
    """Get a SageMaker Pipeline instance.

    Args:
        region: AWS region
        role: SageMaker execution role ARN
        default_bucket: S3 bucket for pipeline artifacts
        pipeline_name: Name of the pipeline
        model_package_group_name: Model package group name for registry
        base_job_prefix: Prefix for SageMaker jobs
        sagemaker_project_name: SageMaker project name
        training_instance_type: Training instance type to use. Defaults to the first type in
            TRAINING_INSTANCE_POOL. That type's entry in TRAINING_HP_OVERRIDES is applied on top of the
            base hyperparameters.

    Returns:
        Pipeline instance
    """
    # Load config from file - config file is mandatory
    config = Config.from_file("configs/dev-config.json")

    print(f"Config SAGEMAKER_ROLE from file: {config.SAGEMAKER_ROLE}")
    print(f"Role parameter from CloudFormation: {role}")
    if role and not config.SAGEMAKER_ROLE:
        config.SAGEMAKER_ROLE = role
        print("Using CloudFormation role (config was empty)")
    else:
        print(f"Using config file role: {config.SAGEMAKER_ROLE}")

    if default_bucket:
        config.S3_BUCKET = default_bucket
    if pipeline_name:
        config.PIPELINE_NAME = pipeline_name
    if model_package_group_name:
        config.MODEL_PACKAGE_GROUP_NAME = model_package_group_name
    if region:
        config.AWS_REGION = region
    print(f"Final SAGEMAKER_ROLE being used: {config.SAGEMAKER_ROLE}")

    # Training instance type and its hyperparameters
    instance_type = training_instance_type or config.training_pool()[0]
    hyperparameters = {
        "epoch": config.EPOCHS,
        "instruction_tuned": config.INSTRUCTION_TUNED,
        "max_input_length": config.MAX_INPUT_LENGTH,
    }
    hyperparameters.update({k: str(v) for k, v in config.TRAINING_HP_OVERRIDES.get(instance_type, {}).items()})
    print(f"Training instance type: {instance_type}")
    print(f"Training hyperparameters: {hyperparameters}")

    if getattr(config, "MLFLOW_TRACKING_ARN", ""):
        mlflow.set_tracking_uri(config.MLFLOW_TRACKING_ARN)
    mlflow_env = {
        "MLFLOW_TRACKING_ARN": config.MLFLOW_TRACKING_ARN,
        "MLFLOW_EXPERIMENT_NAME": f"{config.PIPELINE_NAME}-experiment",
    }

    # Uploads (processing code, training drivers) go to the pipeline's artifact bucket, not the account default.
    pipeline_session = PipelineSession(default_bucket=config.S3_BUCKET)

    # --- Preprocessing: the same PyTorch 2.1 CPU container the v2 PyTorchProcessor used.
    processing_image = retrieve_image_uri(
        "pytorch", config.AWS_REGION, version="2.1", py_version="py310",
        instance_type=config.PROCESSING_INSTANCE_TYPE, image_scope="training",
    )
    processor = ScriptProcessor(
        role=config.SAGEMAKER_ROLE,
        image_uri=processing_image,
        command=["python3"],
        instance_type=config.PROCESSING_INSTANCE_TYPE,
        instance_count=config.PROCESSING_INSTANCE_COUNT,
        env=mlflow_env,
        sagemaker_session=pipeline_session,
    )
    preprocessing_step = ProcessingStep(
        name="PreprocessDollyDataset",
        step_args=processor.run(
            code="pipelines/llama_finetuning/steps/preprocess.py",
            inputs=[],  # Dolly dataset is downloaded inside the job
            outputs=[
                ProcessingOutput(output_name="train", s3_output=ProcessingS3Output(
                    s3_uri=config.TRAIN_DATA, local_path="/opt/ml/processing/train", s3_upload_mode="EndOfJob")),
                ProcessingOutput(output_name="test", s3_output=ProcessingS3Output(
                    s3_uri=config.TEST_DATA, local_path="/opt/ml/processing/test", s3_upload_mode="EndOfJob")),
            ],
            arguments=["--task", "preprocessing"],
        ),
        # Its inputs do not depend on the training type, so when run_pipeline.py retries on another training
        # type the new execution reuses this output.
        cache_config=CacheConfig(enable_caching=True, expire_after="P1D"),
    )

    # --- Fine-tuning with the JumpStart model, as in Lab 3B.
    jumpstart_config = JumpStartConfig(model_id=config.MODEL_ID, model_version=config.MODEL_VERSION,
                                       accept_eula=True)
    train_data = preprocessing_step.properties.ProcessingOutputConfig.Outputs["train"].S3Output.S3Uri
    model_trainer = ModelTrainer.from_jumpstart_config(
        jumpstart_config=jumpstart_config,
        compute=Compute(instance_type=instance_type, instance_count=1),
        input_data_config=[InputData(channel_name="training", data_source=train_data)],
        output_data_config=OutputDataConfig(s3_output_path=f"s3://{config.S3_BUCKET}/{config.S3_PREFIX}/model-output"),
        environment=dict(mlflow_env),
        hyperparameters=hyperparameters,
        role=config.SAGEMAKER_ROLE,
        sagemaker_session=pipeline_session,
        base_job_name="llama-finetune",
    )
    # Register a single model.tar.gz, as the v2 pipeline did (disable_output_compression=False). JumpStart marks
    # this model's output as uncompressed and from_jumpstart_config applies that over any compression_type passed
    # in, so set it afterwards.
    model_trainer.output_data_config.compression_type = "GZIP"
    training_step = TrainingStep(
        name="FineTuneLlama",
        step_args=model_trainer.train(),
        depends_on=[preprocessing_step],
    )

    # --- Registration: the JumpStart inference image plus the trained model.tar.gz, as before.
    inference_image_uri = retrieve_image_uri(
        region=config.AWS_REGION, framework=None, image_scope="inference",
        model_id=config.MODEL_ID, model_version=config.MODEL_VERSION, instance_type="ml.g5.2xlarge",
    )
    model_builder = ModelBuilder(
        image_uri=inference_image_uri,
        s3_model_data_url=training_step.properties.ModelArtifacts.S3ModelArtifacts,
        role_arn=config.SAGEMAKER_ROLE,
        sagemaker_session=pipeline_session,
    )
    register_args = model_builder.register(
            model_package_group_name=model_package_group_name,
            content_types=["application/json"],
            response_types=["application/json"],
            inference_instances=INFERENCE_INSTANCES,
            transform_instances=TRANSFORM_INSTANCES,
            approval_status="PendingManualApproval",
    )
    # ModelBuilder adds SAGEMAKER_PROGRAM / SAGEMAKER_SUBMIT_DIRECTORY with empty values for a model without an
    # entry point. The v2 pipeline registered no such variables, and the deploy repo copies the package's
    # environment onto the endpoint, so drop the empty ones.
    for container in register_args.create_model_package_request["InferenceSpecification"]["Containers"]:
        container["Environment"] = {k: v for k, v in (container.get("Environment") or {}).items() if v != ""}
    register_step = ModelStep(name="RegisterLlamaModel", step_args=register_args, depends_on=[training_step])

    return Pipeline(
        name=pipeline_name,
        steps=[preprocessing_step, training_step, register_step],
        sagemaker_session=pipeline_session,
    )


def get_training_fallback_settings(config_file="configs/dev-config.json"):
    """Training fallback settings read by pipelines/run_pipeline.py.

    Returns:
        dict with the ordered instance type pool, the Pending timeout in seconds, and the name of the
        training step to watch.
    """
    config = Config.from_file(config_file)
    return {
        "pool": config.training_pool(),
        "pending_timeout_seconds": int(config.TRAINING_PENDING_TIMEOUT_SECONDS),
        "training_step_name": "FineTuneLlama",
    }
